import os

import uvicorn


def main() -> None:
    if os.environ.get("NATIVARR_MODE", "").lower() == "worker":
        from . import worker  # convert for a Nativarr server on another machine
        return worker.main()
    uvicorn.run("nativarr.main:app", host=os.environ.get("NATIVARR_HOST", "0.0.0.0"),
                port=int(os.environ.get("NATIVARR_PORT", "8484")), log_level="warning")


if __name__ == "__main__":
    main()
