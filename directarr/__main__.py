import os

import uvicorn


def main() -> None:
    uvicorn.run("directarr.main:app", host=os.environ.get("DIRECTARR_HOST", "0.0.0.0"),
                port=int(os.environ.get("DIRECTARR_PORT", "8484")), log_level="warning")


if __name__ == "__main__":
    main()
