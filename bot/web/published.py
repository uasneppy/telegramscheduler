"""Edit a published post's caption in its channel from the board (Bigger feature 6).

    GET   /api/posts/{id}/published   whether the caption can be changed in the channel, and the post's link
    PATCH /api/posts/{id}/published   {"caption": tagged text}: edit it in the channel, then store it

The server's middlewares already require a signed-in board user, the board's
Origin and X-Board on the PATCH; the post must be the session user's (anyone
else's is 404, like every other post route). Telegram is called through the
scheduler's bot; bot/published_edit.py does the edit and its checks.

Telegram's refusals keep their plain message: a post deleted in the channel, one
Telegram no longer lets the bot edit, or a channel where the bot lost its rights
is 409 (the panel reloads the post); a caption that is too long is 400; flood
control, network trouble and other refusals are 422, shown in the panel.
"""

import asyncio
import logging

from aiohttp import web

from bot.published_edit import PublishedEditError, caption_limit, edit_published_caption, published_target
from bot.web.captions import limit_for, parse_entities_json, tagged_to_caption
from bot.web.errors import WebError, conflict, invalid_request, not_found
from bot.web.queries import get_owned_post, get_post_detail
from bot.web.rules import board_status

logger = logging.getLogger(__name__)

_PATH = "/api/posts/{id:[0-9]{1,20}}/published"
_CONFLICTS = ("not_published", "no_message", "gone", "too_old", "forbidden")


def _web_error(error: PublishedEditError, row: dict | None = None) -> WebError:
    if error.code == "not_found":
        return not_found("Post not found")
    if error.code in _CONFLICTS:
        extra = {"status": board_status(row)} if row else {}
        return conflict(error.message, **extra)
    if error.code == "too_long":
        return invalid_request(error.message)
    return WebError(422, "telegram", error.message)


def published_info(user_id: int, post_id: int) -> dict:
    """Whether the post's caption can be changed in the channel. Blocking; not_found for another's post."""
    row = get_owned_post(user_id, post_id)
    try:
        target = published_target(user_id, post_id)
    except PublishedEditError as error:
        return {"editable": False, "reason": error.message, "link": None, "caption_limit": None}
    return {"editable": True, "reason": None, "link": target["link"], "caption_limit": caption_limit(row)}


async def _info(request: web.Request) -> web.Response:
    post_id = int(request.match_info["id"])
    return web.json_response(await asyncio.to_thread(published_info, request["user_id"], post_id))


async def edit_caption(user_id: int, post_id: int, changes, bot) -> dict:
    """Change the caption of the user's published post in the channel; returns {detail, changed, link}."""
    if not isinstance(changes, dict) or set(changes) != {"caption"}:
        raise invalid_request("Send exactly one field: caption.")
    if not isinstance(changes["caption"], str):
        raise invalid_request("caption must be a string")
    row = await asyncio.to_thread(get_owned_post, user_id, post_id)
    if bot is None:
        raise WebError(503, "unavailable", "The bot is not connected, so the channel can't be changed now.")
    text, entities = await asyncio.to_thread(
        tagged_to_caption, changes["caption"], row["description"], parse_entities_json(row["caption_entities"]),
        limit_for(row["media_type"]),
    )
    try:
        result = await edit_published_caption(bot, user_id, post_id, text, entities)
    except PublishedEditError as error:
        raise _web_error(error, row) from None
    detail = await asyncio.to_thread(get_post_detail, user_id, post_id)
    return {"detail": detail, "changed": result["changed"], "link": result["link"]}


async def _edit(request: web.Request) -> web.Response:
    post_id = int(request.match_info["id"])
    try:
        changes = await request.json()
    except (ValueError, LookupError, RecursionError):
        changes = None
    if not isinstance(changes, dict):
        raise invalid_request("The request body must be a JSON object.")
    logger.info("Web board API: user %s edit published caption of post %s", request["user_id"], post_id)
    bot = getattr(request.app["scheduler"], "bot", None)
    return web.json_response(await edit_caption(request["user_id"], post_id, changes, bot))


def register_routes(app: web.Application) -> None:
    app.router.add_get(_PATH, _info)
    app.router.add_patch(_PATH, _edit)
