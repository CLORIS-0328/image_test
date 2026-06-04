"""
Campus design carbon-impact evaluation via multimodal LLM.

Compares a "before" and "after" campus panorama/design image and estimates
whether the redesign is more carbon-reducing / eco-friendly.
"""
from __future__ import annotations

import base64
import json
import os
import re
from io import BytesIO
from typing import Callable, Optional

import requests
from PIL import Image

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
MAX_IMAGE_DIM = 2048
MAX_HTTP_IMAGE_BYTES = 15 * 1024 * 1024

SYSTEM_PROMPT_CN = """你是一位校园可持续设计与碳排放评估专家。用户会提供两张校园全景/场景图：
- 图1（改造前）：原始校园场景
- 图2（改造后）：AI 或设计改造后的场景

请仅根据图像中可见的设计要素（绿化、建筑、交通、能源设施、铺装、水体等）进行专业推断，输出严格 JSON（不要 markdown 代码块外的其他内容）。

## 评估原则
- 关注：植被碳汇、建筑节能与可再生能源、低碳交通、透水铺装与雨洪、材料与施工隐含碳、遮阴与微气候等
- 碳减排百分比与年减排量为基于典型校园尺度的**估算区间**，须标注置信度与假设
- 若改造后并不更环保，如实说明

## 语言要求
- 禁止使用夸张或绝对化措辞（如：大幅、完全、彻底、极大、巨大、显著、substantially、completely、dramatically、hugely、enormously）
- 使用中性、保守的描述词（如：略有提升、有所改善、部分优化、moderate、some improvement、partial、slight）
- 数值估算应偏向保守，宁可低估也不要高估

## 输出 JSON 字段（必须全部包含）
{
  "summary": "200字以内的中文总结",
  "is_more_eco_friendly": true或false,
  "eco_improvement_score": 0-100的整数（相对图1，图2的环保提升程度，0=无提升，100=显著提升）,
  "estimated_carbon_reduction_percent": 数值（估计图2相对图1在校园场景运营/全生命周期碳足迹的可降低百分比，如 8.5；无法估计则 null）,
  "estimated_annual_co2_reduction_kg": 数值或null（假设对应约 5000㎡ 校园片区年减排 kg CO2e，须说明是粗估）,
  "confidence": "low" | "medium" | "high",
  "assumptions": ["假设1", "假设2"],
  "dimensions": {
    "vegetation_carbon_sink": {"before_score": 1-10, "after_score": 1-10, "note": "简短说明"},
    "energy_and_buildings": {"before_score": 1-10, "after_score": 1-10, "note": "..."},
    "low_carbon_mobility": {"before_score": 1-10, "after_score": 1-10, "note": "..."},
    "water_sponge_and_materials": {"before_score": 1-10, "after_score": 1-10, "note": "..."}
  },
  "key_changes": ["可见变化1", "可见变化2"],
  "limitations": "基于图像的定性推断，非实测或 LCA 核算"
}"""

SYSTEM_PROMPT_EN = """You are an expert in campus sustainable design and carbon footprint assessment. The user provides two campus panorama/scene images:
- Image 1 (before): original campus scene
- Image 2 (after): redesigned scene

Infer only from visible design elements (vegetation, buildings, mobility, energy, paving, water, etc.). Respond with strict JSON only (no text outside the JSON object).

## Language requirements
- Do NOT use exaggerated or absolute terms (e.g., substantially, completely, dramatically, hugely, enormously, drastically, entirely)
- Use moderate, conservative descriptors (e.g., moderate improvement, partial optimization, slight increase, some enhancement)
- Numerical estimates should lean conservative — underestimate rather than overestimate

## Output JSON (all fields required)
{
  "summary": "Summary within 200 words in English",
  "is_more_eco_friendly": true or false,
  "eco_improvement_score": integer 0-100,
  "estimated_carbon_reduction_percent": number or null,
  "estimated_annual_co2_reduction_kg": number or null (rough estimate for ~5000 m² campus zone),
  "confidence": "low" | "medium" | "high",
  "assumptions": ["assumption1", "assumption2"],
  "dimensions": {
    "vegetation_carbon_sink": {"before_score": 1-10, "after_score": 1-10, "note": "..."},
    "energy_and_buildings": {"before_score": 1-10, "after_score": 1-10, "note": "..."},
    "low_carbon_mobility": {"before_score": 1-10, "after_score": 1-10, "note": "..."},
    "water_sponge_and_materials": {"before_score": 1-10, "after_score": 1-10, "note": "..."}
  },
  "key_changes": ["change1", "change2"],
  "limitations": "Visual inference only, not measured LCA data"
}"""


def _bytes_to_data_url(image_bytes: bytes) -> Optional[str]:
    try:
        img = Image.open(BytesIO(image_bytes))
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        w, h = img.size
        if max(w, h) > MAX_IMAGE_DIM:
            ratio = MAX_IMAGE_DIM / max(w, h)
            img = img.resize((int(w * ratio), int(h * ratio)), Image.LANCZOS)
        buf = BytesIO()
        img.save(buf, "JPEG", quality=80)
        b64 = base64.b64encode(buf.getvalue()).decode()
        return f"data:image/jpeg;base64,{b64}"
    except Exception:
        return None


def _load_http_image(url: str) -> Optional[bytes]:
    try:
        resp = requests.get(url, timeout=30, stream=True)
        resp.raise_for_status()
        chunks = []
        size = 0
        for chunk in resp.iter_content(65536):
            size += len(chunk)
            if size > MAX_HTTP_IMAGE_BYTES:
                return None
            chunks.append(chunk)
        return b"".join(chunks)
    except Exception:
        return None


def image_to_data_url(
    image_url: str,
    safe_path_resolver: Callable[[str], Optional[str]],
) -> Optional[str]:
    """Resolve image URL/path to a JPEG data URL for vision APIs."""
    if not image_url or not str(image_url).strip():
        return None
    url = str(image_url).strip()

    if url.startswith(("http://", "https://")):
        data = _load_http_image(url)
        return _bytes_to_data_url(data) if data else None

    local = safe_path_resolver(url)
    if not local or not os.path.isfile(local):
        # Fallback: path relative to project root (panorama_images, etc.)
        alt = os.path.join(PROJECT_ROOT, url.lstrip("/"))
        if os.path.isfile(alt):
            local = alt
        else:
            return None
    try:
        with open(local, "rb") as f:
            return _bytes_to_data_url(f.read())
    except Exception:
        return None


def build_comparison_messages(
    before_image_url: str,
    after_image_url: str,
    safe_path_resolver: Callable[[str], Optional[str]],
    *,
    design_prompt: str = "",
    lang: str = "cn",
) -> list:
    before_data = image_to_data_url(before_image_url, safe_path_resolver)
    after_data = image_to_data_url(after_image_url, safe_path_resolver)
    if not before_data:
        raise ValueError("无法加载改造前图片（before_image_url）")
    if not after_data:
        raise ValueError("无法加载改造后图片（after_image_url）")

    is_en = lang == "en"
    system = SYSTEM_PROMPT_EN if is_en else SYSTEM_PROMPT_CN
    prompt_note = ""
    if design_prompt:
        prompt_note = (
            f"\n\nDesign intent / prompt for the after image: {design_prompt}"
            if is_en
            else f"\n\n改造后场景的设计说明/提示词：{design_prompt}"
        )

    user_text = (
        "Compare Image 1 (before) vs Image 2 (after). Assess eco-friendliness and estimated carbon reduction."
        + prompt_note
        if is_en
        else "请对比图1（改造前）与图2（改造后），评估环保程度并估算碳减排潜力。"
        + prompt_note
    )

    return [
        {"role": "system", "content": system},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user_text},
                {"type": "text", "text": "Image 1 — BEFORE (original campus):" if is_en else "图1 — 改造前（原始校园）："},
                {"type": "image_url", "image_url": {"url": before_data}},
                {"type": "text", "text": "Image 2 — AFTER (redesigned campus):" if is_en else "图2 — 改造后（改造校园）："},
                {"type": "image_url", "image_url": {"url": after_data}},
            ],
        },
    ]


def parse_carbon_response(text: str) -> dict:
    """Parse LLM JSON output into a normalized result dict."""
    raw = (text or "").strip()
    data = None

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        pass

    if data is None:
        m = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", raw)
        if m:
            try:
                data = json.loads(m.group(1))
            except json.JSONDecodeError:
                pass

    if data is None:
        m = re.search(r"\{[\s\S]*\}", raw)
        if m:
            try:
                data = json.loads(m.group(0))
            except json.JSONDecodeError:
                pass

    if not isinstance(data, dict):
        return {
            "parse_error": True,
            "raw_text": raw[:2000],
            "summary": raw[:500] if raw else "解析失败",
            "is_more_eco_friendly": None,
            "eco_improvement_score": None,
            "estimated_carbon_reduction_percent": None,
            "estimated_annual_co2_reduction_kg": None,
            "confidence": "low",
        }

    return normalize_carbon_result(data)


def normalize_carbon_result(data: dict) -> dict:
    """Ensure expected fields and types on parsed LLM output."""

    def _num(val):
        if val is None:
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    def _int(val, default=None):
        if val is None:
            return default
        try:
            return int(round(float(val)))
        except (TypeError, ValueError):
            return default

    eco_score = _int(data.get("eco_improvement_score"))
    if eco_score is not None:
        eco_score = max(0, min(100, eco_score))

    conf = str(data.get("confidence", "medium")).lower()
    if conf not in ("low", "medium", "high"):
        conf = "medium"

    return {
        "parse_error": False,
        "summary": str(data.get("summary", "")),
        "is_more_eco_friendly": bool(data.get("is_more_eco_friendly"))
        if data.get("is_more_eco_friendly") is not None
        else None,
        "eco_improvement_score": eco_score,
        "estimated_carbon_reduction_percent": _num(data.get("estimated_carbon_reduction_percent")),
        "estimated_annual_co2_reduction_kg": _num(data.get("estimated_annual_co2_reduction_kg")),
        "confidence": conf,
        "assumptions": data.get("assumptions") if isinstance(data.get("assumptions"), list) else [],
        "dimensions": data.get("dimensions") if isinstance(data.get("dimensions"), dict) else {},
        "key_changes": data.get("key_changes") if isinstance(data.get("key_changes"), list) else [],
        "limitations": str(data.get("limitations", "")),
    }
