import os

__version__ = "0.5.1"

# This project was called Directarr before 0.3.0. Keep old environment variables working.
for _key, _value in list(os.environ.items()):
    if _key.startswith("DIRECTARR_"):
        os.environ.setdefault("NATIVARR_" + _key[len("DIRECTARR_"):], _value)
