"""Starting the reader never starts paid analysis."""

from research.web import create_app

app = create_app()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8501, access_log=False)
