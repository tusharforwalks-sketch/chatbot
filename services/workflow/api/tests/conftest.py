import os

# Tests run without real keys: APP_ENV=dev lets api_key_auth start with none.
os.environ.setdefault("APP_ENV", "dev")
