"""The web application: users, their projects, and the forms to add both.

Route handlers are sync `def` rather than `async def` deliberately. FastAPI runs
sync handlers in a threadpool, so the blocking SQLAlchemy and httpx calls here
cannot stall the event loop. When streaming agent output arrives it will be one
`async def` endpoint reading a durable log, not a rewrite of these.

Messages are passed between requests as query parameters rather than flash
state, which keeps the app free of session middleware and a signing secret.
"""

from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from workbench.api import router as api_router
from workbench.web import conversations, projects, runs, services, tasks, users

app = FastAPI(title="Workbench")

# Mounted rather than defined here: the JSON routes are a second face on the
# same operations, not a second implementation of them.
app.include_router(api_router)

# One router per topic, so that each page's handlers are one readable file.
for pages in (
    users.router,
    services.router,
    projects.router,
    conversations.router,
    tasks.router,
    runs.router,
):
    app.include_router(pages)

# The site icon (favicons, apple-touch-icon, manifest icons) and its
# manifest — everything else is inline in base.html, so this is the app's
# only static asset directory. Read straight from the checkout via
# `__file__`, same as `web.pages.templates`, so it works under the editable
# install `uv sync` produces without any packaging step.
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
