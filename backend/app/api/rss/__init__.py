"""RSS routes, split by trust boundary.

`public` serves /rss/<token>... without a session (the token is the credential);
`admin` is the session-protected CRUD under /api/rss.
"""
from app.api.rss.admin import admin
from app.api.rss.public import router

__all__ = ["admin", "router"]
