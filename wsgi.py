"""Vercel loads this module.

The platform looks for a top-level Flask instance named `app` in
`wsgi.py` / `index.py` / `app.py` (or the `tool.vercel.entrypoint` setting).
This repo's production router lives in `deploy_server.py`. Re-exporting it
here is what makes a Git deployment serve the API instead of failing with
"no Python entrypoint" or booting the tiny unused `app/boi-rsu/app.py`.
"""

from deploy_server import app
