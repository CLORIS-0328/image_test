bind = "127.0.0.1:5001"
workers = 4
worker_class = "sync"
worker_connections = 1000
timeout = 120
keepalive = 5
max_requests = 1000
max_requests_jitter = 50
preload_app = True  # Preload app to share memory and avoid duplicate cleanup threads
accesslog = "-"
errorlog = "-"
loglevel = "info"
# Enable graceful shutdown
graceful_timeout = 30
