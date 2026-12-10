import os

import uvicorn


def main() -> None:
    uvicorn.run("nativarr.main:app", host=os.environ.get("NATIVARR_HOST", "0.0.0.0"),
                port=int(os.environ.get("NATIVARR_PORT", "8484")), log_level="warning")


if __name__ == "__main__":
    main()
