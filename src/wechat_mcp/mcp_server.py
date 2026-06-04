from __future__ import annotations

import argparse
import asyncio
import logging
import os
import threading
import time
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

from .logging_config import logger
from .add_contact_by_wechat_id_utils import (
    add_contact_by_wechat_id as ax_add_contact_by_wechat_id,
)
from .fetch_messages_by_chat_utils import ChatMessage, fetch_recent_messages
from .publish_moment_utils import publish_moment_without_media as ax_publish_moment
from .reply_to_messages_by_chat_utils import send_message
from .db_contacts import (
    check_db_prerequisites,
    get_contacts_from_db,
    get_sessions_from_db,
    is_db_available,
    sync_databases as db_sync_databases,
)
from .wechat_accessibility import (
    click_element_center,
    collect_all_chat_elements,
    collect_chat_elements,
    find_next_in_sidebar,
    get_current_chat_name,
    get_wechat_ax_app,
    open_chat_for_contact,
    open_chat_via_search_return,
    scroll_down_and_process_batch,
    scroll_sidebar_and_find_chat,
)


mcp = FastMCP("WeChat Helper MCP Server")


# Message polling for autonomous agent responses
class MessagePoller:
    """Background thread to poll WeChat for new messages and notify backend."""

    def __init__(
        self,
        poll_interval_seconds: int = 30,
        backend_webhook_url: str | None = None,
    ):
        self.poll_interval_seconds = poll_interval_seconds
        self.backend_webhook_url = backend_webhook_url or os.getenv(
            "BACKEND_WEBHOOK_URL", "http://localhost:8030/api/v1/agent/incoming-message"
        )
        self.last_message_counts: dict[str, int] = {}
        self.running = False
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        """Start the background polling thread."""
        if self.running:
            return
        self.running = True
        self.thread = threading.Thread(target=self._poll_loop, daemon=True)
        self.thread.start()
        logger.info(
            "message_poller_started",
            extra={
                "interval": self.poll_interval_seconds,
                "webhook_url": self.backend_webhook_url,
            }
        )

    def stop(self) -> None:
        """Stop the background polling thread."""
        self.running = False
        if self.thread:
            self.thread.join(timeout=5)
        logger.info("message_poller_stopped")

    def _poll_loop(self) -> None:
        """Main polling loop that runs in background thread."""
        while self.running:
            try:
                self._check_for_new_messages()
                time.sleep(self.poll_interval_seconds)
            except Exception as e:
                logger.exception(
                    "message_poller_error",
                    extra={"error": str(e)}
                )
                time.sleep(self.poll_interval_seconds)

    def _check_for_new_messages(self) -> None:
        """Check contacts for new messages and send webhooks if detected."""
        try:
            # Get all contacts from database
            if not is_db_available():
                return

            contacts = get_contacts_from_db()
            if not contacts:
                return

            for contact in contacts[:20]:  # Limit to first 20 contacts for performance
                contact_name = contact.get("userName", "")
                if not contact_name:
                    continue

                try:
                    # Fetch recent messages for this contact
                    messages = fetch_recent_messages(last_n=10)
                    current_count = len(messages)

                    # Check if new messages detected
                    last_count = self.last_message_counts.get(contact_name, 0)
                    if current_count > last_count:
                        logger.info(
                            "new_messages_detected",
                            extra={
                                "contact": contact_name,
                                "previous_count": last_count,
                                "current_count": current_count,
                            }
                        )

                        # Send webhook to backend
                        self._send_webhook(contact_name, messages[: current_count - last_count])

                    # Update last seen count
                    self.last_message_counts[contact_name] = current_count

                except Exception as e:
                    logger.warning(
                        "failed_to_check_contact_messages",
                        extra={
                            "contact": contact_name,
                            "error": str(e),
                        }
                    )

        except Exception as e:
            logger.exception(
                "failed_to_check_new_messages",
                extra={"error": str(e)}
            )

    def _send_webhook(self, contact_name: str, new_messages: list[ChatMessage]) -> None:
        """Send webhook to backend with new message details."""
        if not new_messages:
            return

        try:
            # Get the most recent new message
            latest_message = new_messages[-1]

            payload = {
                "contact_id": contact_name,  # Use contact_name as ID
                "contact_name": contact_name,
                "message_content": latest_message.text,
                "sender": latest_message.sender,
                "timestamp": latest_message.timestamp.isoformat(),
            }

            # Send POST request to backend webhook
            response = httpx.post(
                self.backend_webhook_url,
                json=payload,
                timeout=5.0,
            )

            if response.status_code == 200:
                logger.info(
                    "webhook_sent_successfully",
                    extra={
                        "contact": contact_name,
                        "message_count": len(new_messages),
                    }
                )
            else:
                logger.warning(
                    "webhook_send_failed",
                    extra={
                        "contact": contact_name,
                        "status_code": response.status_code,
                    }
                )

        except Exception as e:
            logger.warning(
                "failed_to_send_webhook",
                extra={
                    "contact": contact_name,
                    "error": str(e),
                }
            )


# Global poller instance
_message_poller: MessagePoller | None = None


@mcp.tool()
def list_contacts(user_guided: bool = False) -> list[dict[str, Any]]:
    """
    List ALL contacts from WeChat's local database.

    This reads the decrypted contact.db directly — no scrolling needed.
    Returns every contact and group the logged-in user has, instantly.
    Falls back to the scrolling-based list_recent_chats if the
    decrypted database is not available.

    Args:
        user_guided: If True, wait for user to scroll to top manually before collecting.
                    This is useful when automatic scroll-to-top fails.
    """
    try:
        logger.info("Tool list_contacts called with user_guided=%s", user_guided)

        # Try DB-first approach (instant, complete)
        if is_db_available():
            contacts = get_contacts_from_db()
            if contacts:
                logger.info("Returning %d contacts from DB", len(contacts))
                return contacts
            logger.info("DB available but empty, falling back to scrolling")

        # Fallback: scrolling-based approach
        logger.info("Falling back to scrolling-based list_recent_chats")
        
        # Pre-flight: ensure WeChat is activated and visible
        # Step 1: Use AppleScript to bring WeChat to front (most reliable)
        try:
            import subprocess
            subprocess.run(
                ["osascript", "-e", 'tell application "WeChat" to activate'],
                capture_output=True,
                timeout=5
            )
            logger.info("WeChat activated via AppleScript")
            time.sleep(0.5)  # Give UI time to update
        except Exception as e:
            logger.warning("AppleScript activation failed: %s", e)
        
        # Step 2: Get accessibility reference (this also helps focus)
        try:
            from .wechat_accessibility import get_wechat_ax_app, collect_chat_elements
            ax_app = get_wechat_ax_app()
            logger.info("WeChat accessibility reference obtained")
        except Exception as e:
            logger.warning("Could not get WeChat accessibility: %s", e)
            raise
        
        # Step 3: Wait for WeChat sidebar to be ready (readiness check)
        # WeChat may still be initializing the sidebar on first launch
        max_readiness_checks = 5
        initial_contacts = 0
        for check in range(max_readiness_checks):
            visible = collect_chat_elements(ax_app)
            initial_contacts = len(visible)
            logger.info("Readiness check %d: %d contacts visible", check + 1, initial_contacts)
            
            # If we see a reasonable number of contacts, sidebar is likely ready
            # OR if we've checked enough times, proceed anyway
            if initial_contacts >= 10 or check >= max_readiness_checks - 1:
                break
            
            # Wait a bit for sidebar to populate
            time.sleep(0.8)
        
        logger.info("WeChat readiness complete, proceeding with full collection")
        chat_elements = collect_all_chat_elements(ax_app, user_guided=user_guided)
        result = [
            {"name": name, "type": "group" if "(" in name else "contact", "username": name}
            for name in chat_elements.keys()
        ]
        logger.info("Returning %d contacts from scrolling", len(result))
        return result
    except Exception as exc:
        logger.exception("Error in list_contacts: %s", exc)
        return [{"error": str(exc)}]


@mcp.tool()
def check_db_status() -> dict[str, Any]:
    """
    Check if WeChat database decryption prerequisites are met.
    Returns diagnostic information about keys file, DB directory, and sqlcipher installation.
    """
    logger.info("Tool check_db_status called")
    status = check_db_prerequisites()
    logger.info("DB status: ready=%s", status["ready"])
    return status


@mcp.tool()
def force_db_sync() -> dict[str, Any]:
    """
    Force re-decryption of WeChat databases.
    Use this after generating new keys or if DB files have changed.
    """
    logger.info("Tool force_db_sync called")
    result = db_sync_databases(force=True)
    logger.info("Force sync result: %s", result)
    return {"status": result}


@mcp.tool()
def list_recent_chats() -> list[dict[str, Any]]:
    """
    List recent chat sessions from WeChat's local database.

    This reads the decrypted session.db to get sessions with unread counts,
    last message summaries, and timestamps. Falls back to scrolling the
    WeChat sidebar if the decrypted database is not available.
    """
    try:
        logger.info("Tool list_recent_chats called")

        # Try DB-first approach
        if is_db_available():
            sessions = get_sessions_from_db()
            if sessions:
                logger.info("Returning %d sessions from DB", len(sessions))
                return sessions
            logger.info("DB available but empty, falling back to scrolling")

        # Fallback: scrolling-based approach
        ax_app = get_wechat_ax_app()
        chat_elements = collect_all_chat_elements(ax_app)
        result = [
            {"name": name, "type": "group" if "(" in name else "contact", "username": name}
            for name in chat_elements.keys()
        ]
        logger.info("Returning %d recent chats from scrolling", len(result))
        return result
    except Exception as exc:
        logger.exception("Error in list_recent_chats: %s", exc)
        return [{"error": str(exc)}]


@mcp.tool()
def sync_databases() -> dict[str, Any]:
    """
    Manually trigger re-decryption of WeChat's local databases.

    This re-reads the encrypted databases and updates the decrypted copies.
    Useful after new messages arrive or contacts change. Auto-sync happens
    every 60 seconds, but this forces an immediate sync.
    """
    try:
        logger.info("Tool sync_databases called")
        msg = db_sync_databases(force=True)
        return {"status": msg}
    except Exception as exc:
        logger.exception("Error in sync_databases: %s", exc)
        return {"error": str(exc)}


@mcp.tool()
def fetch_messages_by_chat(
    chat_name: str,
    last_n: int = 6,
    skip_search: bool = True,
    skip_navigation: bool = True,
) -> list[dict[str, Any]]:
    """
    Fetch recent messages from a specific WeChat chat.

    The tool:
    - Look for the chat in the left sidebar session list
    - If found and skip_navigation is False, click it to open the chat
    - If not found and skip_search is False, search for the chat via the search box
    - If not found and skip_search is True (default), return an error
    - Once the chat is open, retrieve recent messages from that chat
    - Uses caching to avoid re-scrolling for the same chat within 30 seconds

    Args:
        chat_name: The name of the contact or group chat.
        last_n: Number of recent messages to fetch (default 6).
        skip_search: If True (default), skip searching via the WeChat search box
                    and only look in the sidebar session list. This avoids the
                    fragile Accessibility API search that can fail.
        skip_navigation: If True (default), skip navigating to the chat and only
                        fetch from the currently open chat. This prevents WeChat
                        from auto-launching during normal UI operations. Set to
                        False only for batch processing.
    """
    try:
        logger.info("Tool fetch_messages_by_chat called for chat=%s, last_n=%d, skip_navigation=%s", chat_name, last_n, skip_navigation)
        current_chat = get_current_chat_name()
        same_chat = current_chat == chat_name if current_chat is not None else False
        logger.info(
            "Current chat title=%r, target=%r, same_chat=%s",
            current_chat,
            chat_name,
            same_chat,
        )
        if not same_chat and not skip_navigation:
            open_result = open_chat_for_contact(chat_name, skip_search=skip_search)
            if isinstance(open_result, dict) and open_result.get("error"):
                # No exact match; surface candidates instead of forcing a chat.
                logger.info(
                    "open_chat_for_contact returned candidates for chat=%s; "
                    "skipping message fetch",
                    chat_name,
                )
                enriched = dict(open_result)
                enriched.setdefault("tool", "fetch_messages_by_chat")
                return [enriched]
        elif not same_chat and skip_navigation:
            # Chat is different but navigation is disabled - return empty or current chat messages
            logger.info("skip_navigation=True, chat=%s not open, returning empty", chat_name)
            return []

        messages: list[ChatMessage] = fetch_recent_messages(
            last_n=last_n,
            chat_name=chat_name,
            skip_scroll_if_at_bottom=True,
            disable_scrolling=False,
        )
        result = [msg.to_dict() for msg in messages]
        logger.info("Returning %d messages for chat=%s", len(result), chat_name)
        return result
    except Exception as exc:
        logger.exception(
            "Error in fetch_messages_by_chat for chat=%s: %s",
            chat_name,
            exc,
        )
        return [
            {
                "error": str(exc),
                "chat_name": chat_name,
            }
        ]


@mcp.tool()
def reply_to_messages_by_chat(
    chat_name: str,
    reply_message: str | None = None,
    contact_name: str | None = None,
    skip_search: bool = True,
) -> dict[str, Any]:
    """
    Optionally send a reply to a chat (contact or group).

    This tool is designed to be driven by the LLM using this MCP:
    - Call fetch_messages_by_chat first to inspect conversation history.
    - Have the LLM compose a reply string.
    - Call this tool with that reply string to send it.

    Args:
        chat_name: The name of the chat (contact or group) to send to.
        reply_message: The message text to send. If None or empty, no message is sent.
        contact_name: Optional override to specify the exact contact name to open.
                     If provided and differs from chat_name, this takes priority.
                     Use this to ensure the message goes to the correct person.
        skip_search: If True (default), skip searching via the WeChat search box
                    and only look in the sidebar session list. This avoids the
                    fragile Accessibility API search that can fail.

    If reply_message is None or empty, no message is sent; the tool still
    ensures the chat is open.
    """
    logger.info(
        "Tool reply_to_messages_by_chat called for chat=%s contact=%s (has_reply=%s)",
        chat_name,
        contact_name or "(same as chat_name)",
        bool(reply_message),
    )
    try:
        # Use contact_name if provided, otherwise fall back to chat_name
        target_chat = contact_name if contact_name else chat_name
        
        current_chat = get_current_chat_name()
        same_chat = current_chat == target_chat if current_chat is not None else False
        logger.info(
            "Current chat title=%r, target=%r, same_chat=%s",
            current_chat,
            target_chat,
            same_chat,
        )
        if not same_chat:
            open_result = open_chat_for_contact(target_chat, skip_search=skip_search)
            if isinstance(open_result, dict) and open_result.get("error"):
                logger.info(
                    "open_chat_for_contact returned candidates for chat=%s; "
                    "skipping reply send",
                    target_chat,
                )
                enriched: dict[str, Any] = {
                    "error": open_result.get("error"),
                    "chat_name": chat_name,
                    "contact_name": contact_name,
                    "candidates": open_result.get("candidates", {}),
                    "reply_message": reply_message,
                    "sent": False,
                    "tool": "reply_to_messages_by_chat",
                }
                return enriched
            
            # Verify the chat actually opened to the correct person
            time.sleep(0.5)  # Wait for WeChat UI to update
            actual_chat = get_current_chat_name()
            if actual_chat != target_chat:
                logger.error(
                    "Chat mismatch: expected %r but WeChat opened %r; aborting send",
                    target_chat,
                    actual_chat,
                )
                return {
                    "error": f"Chat verification failed: tried to open {target_chat!r} but WeChat is showing {actual_chat!r}",
                    "chat_name": chat_name,
                    "contact_name": contact_name,
                    "actual_chat": actual_chat,
                    "reply_message": reply_message,
                    "sent": False,
                }

        sent = False
        if reply_message is not None and reply_message.strip():
            send_message(reply_message)
            sent = True
            logger.info(
                "Reply sent to chat=%s (contact=%s); message length=%d",
                chat_name,
                contact_name or target_chat,
                len(reply_message),
            )

        return {
            "chat_name": chat_name,
            "contact_name": contact_name,
            "reply_message": reply_message,
            "sent": sent,
        }
    except Exception as exc:
        logger.exception(
            "Error in reply_to_messages_by_chat for chat=%s: %s",
            chat_name,
            exc,
        )
        return {
            "error": str(exc),
            "chat_name": chat_name,
        }


@mcp.tool()
def navigate_to_next_in_sidebar_and_fetch(
    remaining_targets: list[str],
    last_n: int = 6,
) -> dict[str, Any]:
    """
    Find the NEXT target from `remaining_targets` that appears while
    scrolling the WeChat sidebar DOWNWARD from its current position,
    click it, and fetch the last `last_n` messages.

    This is the building block of the interleaved batch flow:
    - Frontend calls this tool for the first contact (sidebar at TOP,
      user-guided countdown).
    - The tool scrolls down until any target is visible, clicks it,
      fetches messages, and returns. Scrolling PAUSES here.
    - Frontend then runs the full agent workflow (draft, redraft,
      auto-send or approval) for the returned contact.
    - When agent finishes, frontend calls this tool AGAIN with the
      remaining contacts. Scrolling RESUMES from wherever the sidebar
      currently is (no scroll-to-top).

    Returns a dict:
        { "found": True,  "chat_name": str, "messages": [...], "message_count": int }
    or
        { "found": False, "reason": str, "remaining": [...] }

    Args:
        remaining_targets: Chat/contact names still to be processed.
            The tool returns the FIRST of these that becomes visible
            while scrolling down.
        last_n: Number of recent messages to fetch once the chat is open.
    """
    logger.info(
        "[NAVIGATE-NEXT-TOOL] ===== navigate_to_next_in_sidebar_and_fetch called =====",
    )
    logger.info(
        "[NAVIGATE-NEXT-TOOL] remaining=%r last_n=%d",
        remaining_targets,
        last_n,
    )

    if not remaining_targets:
        return {"found": False, "reason": "no remaining targets", "remaining": []}

    ax_app = get_wechat_ax_app()

    try:
        name, element = find_next_in_sidebar(
            ax_app, list(remaining_targets), max_scrolls=200
        )
    except Exception as exc:
        logger.exception("[NAVIGATE-NEXT-TOOL] find_next_in_sidebar raised: %s", exc)
        return {
            "found": False,
            "reason": f"scroll error: {exc}",
            "remaining": list(remaining_targets),
        }

    if name is None or element is None:
        logger.warning(
            "[NAVIGATE-NEXT-TOOL] ✗ No remaining targets found before sidebar bottom"
        )
        return {
            "found": False,
            "reason": "reached sidebar bottom",
            "remaining": list(remaining_targets),
        }

    logger.info(
        "[NAVIGATE-NEXT-TOOL] ✓ Target %r located; clicking element", name
    )
    try:
        click_element_center(element)
        time.sleep(0.8)
    except Exception as exc:
        logger.exception("[NAVIGATE-NEXT-TOOL] click_element_center failed: %s", exc)
        return {
            "found": False,
            "reason": f"click failed: {exc}",
            "remaining": list(remaining_targets),
        }

    # Retry chat name verification — WeChat may need time to load the title
    current = get_current_chat_name()
    for attempt in range(3):
        if current is not None and (current == name or current.strip().lower() == name.strip().lower()):
            break
        if attempt < 2:
            logger.info(
                "[NAVIGATE-NEXT-TOOL] Chat title not yet loaded (attempt %d), current=%r, waiting...",
                attempt + 1,
                current,
            )
            time.sleep(0.5)
            current = get_current_chat_name()

    logger.info(
        "[NAVIGATE-NEXT-TOOL] After click: current_chat=%r expected=%r",
        current,
        name,
    )
    if current != name and (current or "").strip().lower() != name.strip().lower():
        logger.warning(
            "[NAVIGATE-NEXT-TOOL] ✗ Navigation verification failed; "
            "landed on %r instead of %r",
            current,
            name,
        )
        return {
            "found": False,
            "reason": f"landed on {current!r} instead of {name!r}",
            "remaining": list(remaining_targets),
        }

    try:
        messages: list[ChatMessage] = fetch_recent_messages(
            last_n=last_n,
            chat_name=name,
            skip_scroll_if_at_bottom=True,
            disable_scrolling=False,
        )
    except Exception as exc:
        logger.exception(
            "[NAVIGATE-NEXT-TOOL] fetch_recent_messages failed for %r: %s",
            name,
            exc,
        )
        return {
            "found": True,
            "chat_name": name,
            "messages": [],
            "message_count": 0,
            "error": f"fetch_recent_messages failed: {exc}",
        }

    logger.info(
        "[NAVIGATE-NEXT-TOOL] ✓ Fetched %d messages for %r; returning to caller "
        "(scroll is PAUSED until next call)",
        len(messages),
        name,
    )
    return {
        "found": True,
        "chat_name": name,
        "messages": [msg.to_dict() for msg in messages],
        "message_count": len(messages),
    }


@mcp.tool()
def batch_navigate_and_fetch(
    chat_names: list[str],
    last_n: int = 6,
    assume_at_top: bool = True,
) -> list[dict[str, Any]]:
    """
    Navigate to each contact's chat page and fetch recent messages sequentially.

    Primary strategy (search + Return for each contact):
    For each contact, use the global search-bar + Return key to directly
    navigate to the chat. This is fast and reliable for contacts that are
    searchable by name.

    Fallback strategy (single top-to-bottom pass):
    Any targets that failed the search approach are retried using a slow
    downward pass through the sidebar. The caller (frontend) is expected
    to have asked the user to scroll the WeChat sidebar to the top.

    Args:
        chat_names: List of contact/group names to process.
        last_n: Number of recent messages to fetch per chat (default 6).
        assume_at_top: When True (default), assume the sidebar has already
            been scrolled to the top by the user. When False, the tool
            still does a downward pass from wherever the sidebar currently
            is (less reliable if the target is above the viewport).
    """
    logger.info(
        "Tool batch_navigate_and_fetch called: %d contacts, assume_at_top=%s",
        len(chat_names),
        assume_at_top,
    )
    ax_app = get_wechat_ax_app()

    # Preserve caller ordering in the response by keeping a dict keyed on name.
    results_by_name: dict[str, dict[str, Any]] = {
        name: {
            "chat_name": name,
            "messages": [],
            "error": "Not reached during batch processing",
        }
        for name in chat_names
    }

    def _process_contact(name: str, element: Any) -> None:
        """Click an already-visible contact, verify navigation, fetch messages."""
        logger.info("---------- Processing %r ----------", name)
        click_element_center(element)
        time.sleep(0.6)

        current = get_current_chat_name()
        logger.info("After click: current_chat=%r target=%r", current, name)
        if current != name and (current or "").strip().lower() != name.strip().lower():
            results_by_name[name] = {
                "chat_name": name,
                "messages": [],
                "error": f"Navigation landed on '{current}' instead of '{name}'",
            }
            return

        try:
            messages: list[ChatMessage] = fetch_recent_messages(
                last_n=last_n,
                chat_name=name,
                skip_scroll_if_at_bottom=True,
                disable_scrolling=False,
            )
            logger.info("Fetched %d messages for %r", len(messages), name)
            results_by_name[name] = {
                "chat_name": name,
                "messages": [msg.to_dict() for msg in messages],
                "message_count": len(messages),
            }
        except Exception as fetch_exc:
            logger.exception("fetch_recent_messages(%r) failed: %s", name, fetch_exc)
            results_by_name[name] = {
                "chat_name": name,
                "messages": [],
                "error": f"fetch_recent_messages failed: {fetch_exc}",
            }

    # === Phase 1: search+Return for each contact (fast, reliable) ===
    for name in chat_names:
        try:
            logger.info("Phase 1: search+Return for %r", name)
            success = open_chat_via_search_return(name)
            logger.info("search+Return for %r: %s", name, success)
            if not success:
                logger.warning("search+Return failed for %r, skipping (no scroll fallback)", name)
                results_by_name[name] = {
                    "chat_name": name,
                    "messages": [],
                    "error": "Search failed, contact not found via search",
                }
                continue
            messages = fetch_recent_messages(
                last_n=last_n,
                chat_name=name,
                skip_scroll_if_at_bottom=True,
                disable_scrolling=False,
            )
            results_by_name[name] = {
                "chat_name": name,
                "messages": [msg.to_dict() for msg in messages],
                "message_count": len(messages),
            }
            logger.info("Phase 1: Successfully fetched %d messages for %r", len(messages), name)
        except Exception as exc:
            logger.exception("search+Return failed for %r: %s", name, exc)
            results_by_name[name] = {
                "chat_name": name,
                "messages": [],
                "error": str(exc),
            }

    results = [results_by_name[name] for name in chat_names]
    succeeded = sum(1 for r in results if "error" not in r)
    logger.info(
        "batch_navigate_and_fetch complete: %d/%d contacts succeeded",
        succeeded,
        len(chat_names),
    )
    return results


@mcp.tool()
def add_contact_by_wechat_id(
    wechat_id: str,
    friending_msg: str | None = None,
    remark: str | None = None,
    tags: str | None = None,
    privacy: str | None = None,
    hide_my_posts: bool = False,
    hide_their_posts: bool = False,
) -> dict[str, Any]:
    """
    Add a new contact using a WeChat ID.

    This tool automates the WeChat flow:
    - Type the given WeChat ID into the global search box.
    - Click the "Search WeChat ID" card under the "More" section.
    - In the "Add Contacts" window, click "Add to Contacts".
    - In the "Send Friend Request" window, optionally customize the
      friending message, remark, and privacy options, then confirm.

    The `privacy` argument controls the "Privacy" section of the
    friend-request window:
    - "all" (default) selects "Chats, Moments, WeRun, etc." and applies
      the `hide_my_posts` / `hide_their_posts` flags.
    - "chats_only" selects "Chats Only" and ignores the hide flags.
    """
    logger.info(
        "Tool add_contact_by_wechat_id called for ID=%s (privacy=%r, hide_my_posts=%s, hide_their_posts=%s)",
        wechat_id,
        privacy,
        hide_my_posts,
        hide_their_posts,
    )
    try:
        result = ax_add_contact_by_wechat_id(
            wechat_id=wechat_id,
            friending_msg=friending_msg,
            remark=remark,
            tags=tags,
            privacy=privacy,
            hide_my_posts=hide_my_posts,
            hide_their_posts=hide_their_posts,
        )
        return result
    except Exception as exc:
        logger.exception(
            "Error in add_contact_by_wechat_id for ID=%s: %s",
            wechat_id,
            exc,
        )
        return {
            "error": str(exc),
            "wechat_id": wechat_id,
        }


@mcp.tool()
def publish_moment_without_media(
    content: str,
    publish: bool = True,
) -> dict[str, Any]:
    """
    Publish a Moments post containing only text (no media).

    This will:
    - Open the main WeChat window and click the "Moments" button.
    - Long-press the "Post" button in the Moments window to open the
      composer sheet.
    - Fill the text entry area with the provided content.
    - If `publish` is True (default), click the "Post" button in the
      sheet to publish the moment; if False, leave the composer open
      without sending.
    """
    logger.info(
        "Tool publish_moment_without_media called (content_length=%d, publish=%s)",
        len(content) if isinstance(content, str) else -1,
        publish,
    )
    try:
        result = ax_publish_moment(content=content, publish=publish)
        return result
    except Exception as exc:
        logger.exception("Error in publish_moment_without_media: %s", exc)
        return {
            "error": str(exc),
            "content": content,
        }


def main() -> None:
    """
    Entry point for the WeChat MCP server.
    """
    parser = argparse.ArgumentParser(description="WeChat Helper MCP Server")
    parser.add_argument(
        "--mcp-debug",
        action="store_true",
        help="Enable detailed MCP protocol debugging logs",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http", "sse"],
        default="stdio",
        help="Transport protocol to use (default: stdio)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port for HTTP/SSE transport (default: 8000)",
    )
    parser.add_argument(
        "--host",
        type=str,
        default="127.0.0.1",
        help="Host to bind for HTTP/SSE transport (default: 127.0.0.1, use 0.0.0.0 for Docker)",
    )
    parser.add_argument(
        "--enable-polling",
        action="store_true",
        help="Enable background message polling for autonomous agent responses",
    )
    parser.add_argument(
        "--poll-interval",
        type=int,
        default=30,
        help="Polling interval in seconds for message checking (default: 30)",
    )
    parser.add_argument(
        "--backend-webhook-url",
        type=str,
        default=None,
        help="Backend webhook URL for incoming message notifications",
    )

    args = parser.parse_args()

    if args.mcp_debug:
        logging.getLogger("mcp").setLevel(logging.DEBUG)
        logging.getLogger("anyio").setLevel(logging.DEBUG)
        logging.getLogger("httpx").setLevel(logging.DEBUG)
        logger.setLevel(logging.DEBUG)

        debug_formatter = logging.Formatter(
            "%(asctime)s - %(name)s - %(levelname)s - "
            "%(funcName)s:%(lineno)d - %(message)s"
        )
        for handler in logging.getLogger().handlers:
            handler.setFormatter(debug_formatter)

    # Set port and host in mcp settings if specified (for HTTP/SSE transports)
    if args.port != 8000:
        mcp.settings.port = args.port
    if args.host != "127.0.0.1":
        mcp.settings.host = args.host

    logger.info("Starting WeChat Helper MCP Server")
    logger.info("Transport: %s", args.transport)
    logger.info("Host: %s", args.host)
    logger.info("Port: %s", args.port)
    logger.info("MCP Debug mode: %s", args.mcp_debug)
    logger.info("Message polling enabled: %s", args.enable_polling)

    # Start message poller if enabled
    global _message_poller
    if args.enable_polling:
        _message_poller = MessagePoller(
            poll_interval_seconds=args.poll_interval,
            backend_webhook_url=args.backend_webhook_url,
        )
        _message_poller.start()

    try:
        if args.transport == "stdio":
            mcp.run()
        elif args.transport == "streamable-http":
            mcp.run(transport="streamable-http")
        elif args.transport == "sse":
            mcp.run(transport="sse")
    finally:
        # Stop poller on shutdown
        if _message_poller:
            _message_poller.stop()


if __name__ == "__main__":
    main()
