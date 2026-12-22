"""WSGI entry point for production deployments (Gunicorn / Render)."""

from app import app, init_db

init_db()

if __name__ == "__main__":
    app.run()
