"""Production WSGI entry point for the smol-assist web service."""

from smol_assist.app import create_app

app = create_app()
