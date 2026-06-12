from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Callable

import AppKit
from ApplicationServices import (
    AXUIElementCreateApplication,
    AXUIElementCopyAttributeValue,
    AXUIElementPerformAction,
    AXUIElementSetAttributeValue,
    AXValueGetType,
    AXValueGetValue,
    kAXChildrenAttribute,
    kAXIdentifierAttribute,
    kAXListRole,
    kAXPositionAttribute,
    kAXRaiseAction,
    kAXRoleAttribute,
    kAXSizeAttribute,
    kAXStaticTextRole,
    kAXTextAreaRole,
    kAXTitleAttribute,
    kAXValueAttribute,
    kAXValueCGPointType,
    kAXValueCGSizeType,
    kAXWindowRole,
)
from Quartz import (
    CGEventCreateKeyboardEvent,
    CGEventCreateMouseEvent,
    CGEventCreateScrollWheelEvent,
    CGEventPost,
    CGEventSetFlags,
    CGEventSetLocation,
    CGPoint,
    kCGEventFlagMaskCommand,
    kCGEventLeftMouseDown,
    kCGEventLeftMouseUp,
    kCGEventMouseMoved,
    kCGHIDEventTap,
    kCGScrollEventUnitLine,
)

from .logging_config import logger


def ax_get(element, attribute):
    err, value = AXUIElementCopyAttributeValue(element, attribute, None)
    if err != 0:
        return None
    return value


def dfs(element, predicate: Callable[[Any, Any, Any, Any], bool], depth: int = 0, max_depth: int = 100):
    """
    Depth-first search through the accessibility tree.
    Returns the first element that matches the predicate.
    
    Args:
        element: Starting element to search from
        predicate: Function that takes (element, role, title, identifier) and returns bool
        depth: Current depth in the tree (for recursion limit)
        max_depth: Maximum depth to traverse to prevent RecursionError
    """
    if depth > max_depth:
        logger.warning("dfs reached max depth %d, stopping traversal", max_depth)
        return None
    
    role = ax_get(element, kAXRoleAttribute)
    title = ax_get(element, kAXTitleAttribute)
    identifier = ax_get(element, kAXIdentifierAttribute)

    if predicate(element, role, title, identifier):
        return element

    children = ax_get(element, kAXChildrenAttribute) or []
    for child in children:
        found = dfs(child, predicate, depth + 1, max_depth)
        if found is not None:
            return found
    return None


def get_wechat_ax_app() -> Any:
    """
    Get the AX UI element representing the WeChat application and bring
    it to the foreground. Returns the main window element, not the application element.
    """
    logger.info("[WECHAT_DETECTION] Attempting to find WeChat app...")
    bundle_id = "com.tencent.xinWeChat"
    apps = AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_(
        bundle_id
    )
    logger.info("[WECHAT_DETECTION] Found %d apps with bundle_id=%s", len(apps) if apps else 0, bundle_id)
    if not apps:
        # Log all running apps for debugging
        logger.warning("[WECHAT_DETECTION] WeChat not found, logging all running apps...")
        all_apps = AppKit.NSRunningApplication.runningApplications()
        for app in all_apps:
            logger.warning("[WECHAT_DETECTION] Running app: bundle_id=%s, name=%s", app.bundleIdentifier(), app.localizedName())
        raise RuntimeError("WeChat is not running")

    app = apps[0]
    logger.info("[WECHAT_DETECTION] Found WeChat: bundle_id=%s, pid=%s", bundle_id, app.processIdentifier())
    app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
    logger.info(
        "Activated WeChat (bundle_id=%s, pid=%s)", bundle_id, app.processIdentifier()
    )
    time.sleep(0.3)

    # Get the application element first
    ax_app = AXUIElementCreateApplication(app.processIdentifier())

    # Find the main window (try common WeChat window titles)
    for title in ["WeChat", "微信", ""]:
        window = _find_window_by_title(ax_app, title)
        if window:
            logger.info("Found WeChat window with title: %s", title)
            return window

    # Fallback: return the application element if no window found
    logger.warning("Could not find WeChat window, returning application element")
    return ax_app


def _find_window_by_title(ax_app: Any, title: str):
    """
    Locate a top-level WeChat window with the given title.
    """

    def is_window(el, role, current_title, identifier):
        return (
            role == kAXWindowRole
            and isinstance(current_title, str)
            and current_title == title
        )

    return dfs(ax_app, is_window)


def _wait_for_window(ax_app: Any, title: str, timeout: float = 5.0):
    """
    Wait for a window with the given title to appear, returning the AX
    element or None if the timeout expires.
    """
    end = time.time() + timeout
    while time.time() < end:
        window = _find_window_by_title(ax_app, title)
        if window is not None:
            logger.info("Found window %r", title)
            return window
        time.sleep(0.1)
    logger.warning("Timed out waiting for window %r", title)
    return None


def _normalize_chat_title(name: str) -> str:
    """
    Normalize a WeChat chat title.

    In particular, strip a trailing "(<digits>)" suffix that WeChat
    appends for group chats to indicate member count, e.g.:
    "My Group(23)" -> "My Group".
    """
    name = name.strip()
    # Remove trailing "(number)" if present.
    name = re.sub(r"\(\d+\)$", "", name).strip()
    return name


def get_current_chat_name() -> str | None:
    """
    Return the display name of the currently open chat, if available.
    """
    ax_app = get_wechat_ax_app()

    def is_chat_title(el, role, title, identifier):
        return role == kAXStaticTextRole and identifier == "big_title_line_h_view"

    title_el = dfs(ax_app, is_chat_title)
    if title_el is None:
        logger.warning("Could not locate current chat title element via AX")
        return None

    value = ax_get(title_el, kAXValueAttribute)
    if isinstance(value, str) and value.strip():
        return _normalize_chat_title(value)

    title = ax_get(title_el, kAXTitleAttribute)
    if isinstance(title, str) and title.strip():
        return _normalize_chat_title(title)

    return None


def collect_chat_elements(ax_app) -> dict[str, Any]:
    """
    Collect chat elements from the left session list keyed by display name.
    """
    results: dict[str, Any] = {}

    def walk(element):
        role = ax_get(element, kAXRoleAttribute)
        identifier = ax_get(element, kAXIdentifierAttribute)
        if isinstance(role, str) and role == kAXStaticTextRole:
            if isinstance(identifier, str) and identifier.startswith("session_item_"):
                chat_name = identifier[len("session_item_") :]
                if chat_name:
                    results[chat_name] = element

        children = ax_get(element, kAXChildrenAttribute) or []
        for child in children:
            walk(child)

    walk(ax_app)
    logger.info("Collected %d chat elements from session list", len(results))
    return results


def _visible_chat_names(ax_app) -> list[str]:
    """Return currently visible chat names in traversal order."""
    return list(collect_chat_elements(ax_app).keys())


def _viewport_signature(names: list[str]) -> tuple[str, str, int]:
    """Create a compact signature for the current visible sidebar viewport."""
    if not names:
        return ("", "", 0)
    return (names[0], names[-1], len(names))


def _find_session_list(ax_app):
    """
    Find the AX scroll area that contains the session list in the WeChat sidebar.
    This is the scrollable container holding session_item_ elements.
    Searches up to 5 levels deep in the accessibility tree.
    """

    def _contains_session_item(element, depth: int = 0) -> bool:
        """Recursively check if element contains a session_item_ descendant."""
        if depth > 5:
            return False
        children = ax_get(element, kAXChildrenAttribute) or []
        for child in children:
            child_id = ax_get(child, kAXIdentifierAttribute)
            if isinstance(child_id, str) and child_id.startswith("session_item_"):
                return True
            if _contains_session_item(child, depth + 1):
                return True
        return False

    def is_scroll_area(el, role, title, identifier):
        # The session list is typically an AXScrollArea or AXList containing session items
        if role not in (kAXListRole, "AXScrollArea"):
            return False
        return _contains_session_item(el)

    return dfs(ax_app, is_scroll_area)


def _find_scrollbar(scroll_area) -> Any | None:
    """
    Find the vertical scrollbar element within a scroll area.
    Returns the AX element for the scrollbar if found.
    """
    def walk(element, depth=0):
        if depth > 10:
            return None
        role = ax_get(element, kAXRoleAttribute)
        # Scrollbars have role "AXScrollBar" or similar
        if role == "AXScrollBar":
            return element
        children = ax_get(element, kAXChildrenAttribute) or []
        for child in children:
            result = walk(child, depth + 1)
            if result is not None:
                return result
        return None

    return walk(scroll_area)


def _scroll_to_top_via_value(scrollbar) -> bool:
    """
    Scroll to top by directly setting the scrollbar's value attribute to 0.
    Returns True if successful, False otherwise.
    """
    try:
        # Get current value to verify we can read it
        current_value = ax_get(scrollbar, kAXValueAttribute)
        logger.info("Current scrollbar value: %s", current_value)

        # Try to set value to 0 (top)
        err = AXUIElementSetAttributeValue(scrollbar, kAXValueAttribute, 0.0)
        if err == 0:
            logger.info("Successfully set scrollbar value to 0 (top)")
            time.sleep(0.5)  # Wait for UI to update
            return True
        else:
            logger.warning("Failed to set scrollbar value, AX error: %d", err)
            return False
    except Exception as e:
        logger.warning("Exception while setting scrollbar value: %s", e)
        return False


def _wait_for_user_scroll_stop(ax_app, timeout: int = 30) -> bool:
    """
    Wait for the user to stop scrolling by monitoring viewport changes.
    Returns True when user has stopped scrolling for 2 seconds.
    """
    logger.info("[USER-GUIDED MODE] _wait_for_user_scroll_stop called - waiting for user to scroll to top and stop (monitoring viewport changes)...")
    start_time = time.time()
    last_change_time = time.time()
    prev_names = _visible_chat_names(ax_app)
    prev_sig = _viewport_signature(prev_names)
    logger.info("[USER-GUIDED MODE] Initial viewport: %s (first=%s, last=%s, count=%d)", prev_sig, prev_names[0] if prev_names else "None", prev_names[-1] if prev_names else "None", len(prev_names))
    
    check_count = 0
    while time.time() - start_time < timeout:
        check_count += 1
        time.sleep(0.5)  # Check every 500ms
        
        curr_names = _visible_chat_names(ax_app)
        curr_sig = _viewport_signature(curr_names)
        
        if curr_sig != prev_sig:
            # Viewport changed, user is still scrolling
            last_change_time = time.time()
            prev_sig = curr_sig
            logger.info("[USER-GUIDED MODE] Check #%d: Viewport changed (user scrolling): %s (first=%s, last=%s, count=%d)", check_count, curr_sig, curr_names[0] if curr_names else "None", curr_names[-1] if curr_names else "None", len(curr_names))
        else:
            # Viewport unchanged, check if 2 seconds have passed
            time_since_change = time.time() - last_change_time
            logger.info("[USER-GUIDED MODE] Check #%d: Viewport stable for %.1fs (need 2.0s): %s", check_count, time_since_change, curr_sig)
            if time_since_change >= 2.0:
                logger.info("[USER-GUIDED MODE] ✓ User stopped scrolling for 2 seconds (viewport stable)")
                return True
    
    logger.warning("[USER-GUIDED MODE] ✗ Timeout waiting for user to stop scrolling (checked %d times)", check_count)
    return False


def _get_sidebar_scroll_center(ax_app) -> tuple[float, float] | None:
    """
    Get a scroll position for the WeChat sidebar.
    Uses WeChat window position to calculate a fixed offset for reliable scrolling.
    """
    # Get WeChat window position
    window_pos = ax_get(ax_app, kAXPositionAttribute)
    window_size = ax_get(ax_app, kAXSizeAttribute)
    
    if window_pos is not None and window_size is not None:
        origin = axvalue_to_point(window_pos)
        size = axvalue_to_size(window_size)
        if origin is not None and size is not None:
            wx, wy = origin
            ww, wh = size
            # Calculate scroll center: left side of window, 1/3 down from top
            # This should be in the sidebar area regardless of window position
            scroll_x = wx + 150  # 150px from left edge (sidebar area)
            scroll_y = wy + wh * 0.33  # 1/3 down from top
            logger.info("Using window-based scroll center: (%.1f, %.1f) (window: %.1f,%.1f size: %.1fx%.1f)", 
                       scroll_x, scroll_y, wx, wy, ww, wh)
            return (scroll_x, scroll_y)
    
    # Fallback to original method if window position unavailable
    logger.warning("Could not get window position, trying element-based method")
    session_list = _find_session_list(ax_app)
    if session_list is not None:
        try:
            center = get_list_center(session_list)
            logger.info("Using session list container center: (%.1f, %.1f)", center[0], center[1])
            return center
        except RuntimeError:
            pass

    # Final fallback: find any session_item_ element
    def walk(element, depth=0):
        if depth > 10:
            return None
        identifier = ax_get(element, kAXIdentifierAttribute)
        if isinstance(identifier, str) and identifier.startswith("session_item_"):
            pos_ref = ax_get(element, kAXPositionAttribute)
            size_ref = ax_get(element, kAXSizeAttribute)
            origin = axvalue_to_point(pos_ref)
            size = axvalue_to_size(size_ref)
            if origin is not None and size is not None:
                x, y = origin
                w, h = size
                return (x + w * 0.5, y + h * 0.5)
        children = ax_get(element, kAXChildrenAttribute) or []
        for child in children:
            result = walk(child, depth + 1)
            if result is not None:
                return result
        return None

    center = walk(ax_app)
    if center is not None:
        logger.info("Using fallback scroll center from session_item_ element: (%.1f, %.1f)", center[0], center[1])
    else:
        logger.warning("Could not find any scroll center")
    return center


def _hover_sidebar(center: tuple[float, float]) -> None:
    """Move the mouse cursor over the sidebar (NO click) so scroll events route to WeChat."""
    cx, cy = center
    event = CGEventCreateMouseEvent(None, kCGEventMouseMoved, CGPoint(cx, cy), 0)
    CGEventPost(kCGHIDEventTap, event)
    time.sleep(0.05)


def _activate_wechat_app() -> None:
    """Bring WeChat to the foreground using NSRunningApplication."""
    bundle_id = "com.tencent.xinWeChat"
    apps = AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle_id)
    if apps:
        apps[0].activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
        logger.info("Re-activated WeChat app via NSRunningApplication")


def _collect_with_retry(ax_app, max_retries: int = 2, user_guided: bool = False) -> dict[str, Any]:
    """Run collection once and return results."""
    logger.info("Contact collection attempt 1/1 (user_guided=%s)", user_guided)
    try:
        result = _collect_all_chat_elements_impl(ax_app, user_guided=user_guided)
        logger.info("Collected %d contacts", len(result))
        return result
    except Exception as e:
        logger.warning("Collection failed: %s", e)
        raise RuntimeError("error fetching your contacts") from e


def collect_all_chat_elements(
    ax_app,
    max_scrolls: int = 200,
    scroll_lines: int = 5,
    stable_threshold: int = 10,
    user_guided: bool = False,
) -> dict[str, Any]:
    """
    Collect ALL chat elements from the left session list by scrolling down
    repeatedly until no new contacts appear.

    Args:
        ax_app: WeChat accessibility element.
        max_scrolls: Maximum number of scroll attempts before giving up.
        scroll_lines: Number of lines to scroll per attempt.
        stable_threshold: Number of consecutive scrolls with no new contacts
                          before declaring the list complete.
        user_guided: If True, wait for user to scroll to top manually before collecting.

    Returns:
        Dict mapping chat name to accessibility element for all contacts.
    """
    return _collect_with_retry(ax_app, max_retries=2, user_guided=user_guided)


def _collect_all_chat_elements_impl(
    ax_app,
    max_scrolls: int = 200,
    scroll_lines: int = 5,
    stable_threshold: int = 10,
    user_guided: bool = False,
) -> dict[str, Any]:
    """
    Internal implementation of contact collection.
    Scrolls from top to bottom, collecting every visible contact.

    Args:
        user_guided: If True, wait for user to scroll to top manually before collecting.
    """
    logger.info("[USER-GUIDED MODE] _collect_all_chat_elements_impl called with user_guided=%s", user_guided)
    all_results: dict[str, Any] = {}

    # Step 1: Get scroll center and ensure WeChat is focused.
    center = _get_sidebar_scroll_center(ax_app)
    if center is None:
        initial = collect_chat_elements(ax_app)
        all_results.update(initial)
        logger.info("No scroll center found; returning %d visible contacts", len(all_results))
        return all_results

    # Move cursor over the sidebar so macOS routes scroll events to WeChat.
    # DO NOT click — clicking would open a chat and break the sidebar.
    _hover_sidebar(center)

    # Step 2: Scroll to the top (user-guided or automatic)
    if user_guided:
        logger.info("[USER-GUIDED MODE] === USER-GUIDED MODE ENABLED ===")
        logger.info("[USER-GUIDED MODE] Waiting 5 seconds for you to scroll to the top manually...")
        time.sleep(5.0)
        logger.info("[USER-GUIDED MODE] Wait complete, proceeding with automatic scroll-down to collect all contacts")
        names = _visible_chat_names(ax_app)
        sig = _viewport_signature(names)
        logger.info("[USER-GUIDED MODE] Current viewport after 5s wait: %s (first=%s, last=%s, count=%d)", sig, names[0] if names else "None", names[-1] if names else "None", len(names))
    else:
        # AUTOMATIC SCROLL-TO-TOP (COMMENTED OUT - using user-guided mode only)
        # logger.info("[USER-GUIDED MODE] Automatic mode: Attempting to scroll to top via scrollbar value manipulation...")
        # session_list = _find_session_list(ax_app)
        # if session_list is not None:
        #     scrollbar = _find_scrollbar(session_list)
        #     if scrollbar is not None:
        #         success = _scroll_to_top_via_value(scrollbar)
        #         if success:
        #             names = _visible_chat_names(ax_app)
        #             sig = _viewport_signature(names)
        #             logger.info("After scrollbar value set to 0: %s (first=%s, last=%s, count=%d)", sig, names[0] if names else "None", names[-1] if names else "None", len(names))
        #         else:
        #             logger.info("Scrollbar value manipulation failed, falling back to keyboard Page Up")
        #     else:
        #         logger.info("Scrollbar not found, falling back to keyboard Page Up")
        # else:
        #     logger.info("Session list not found, falling back to keyboard Page Up")

        # # Fallback: keyboard Page Up if scrollbar manipulation failed
        # if session_list is None or scrollbar is None or not success:
        #     logger.info("Scrolling to top using keyboard Page Up (fallback)...")
        #     for i in range(30):
        #         post_key(116)  # Page Up (keycode 116)
        #         time.sleep(0.05)
        #     time.sleep(0.5)

        # names = _visible_chat_names(ax_app)
        # sig = _viewport_signature(names)
        # logger.info("After scroll-to-top: %s (first=%s, last=%s, count=%d)", sig, names[0] if names else "None", names[-1] if names else "None", len(names))
        
        logger.warning("[USER-GUIDED MODE] Automatic scroll-to-top disabled - please enable user-guided mode to collect contacts")
        return {}

    # Collect initially visible contacts (now at the top)
    initial = collect_chat_elements(ax_app)
    all_results.update(initial)
    logger.info("Initial collection (from top): %d contacts", len(all_results))

    if not all_results:
        return all_results

    # Step 3: Scroll down item by item from top to bottom.
    # Track the last contact name seen to detect when we've reached the bottom.
    prev_last_name = names[-1] if names else None
    same_bottom_count = 0
    max_same_bottom = 15  # Stop after this many scrolls with no new bottom contact

    logger.info("Starting scroll DOWN from top (scroll DOWN moves content toward BOTTOM)...")
    for i in range(max_scrolls):
        # Scroll down by one item
        post_scroll(center, -2)  # Small scroll down
        time.sleep(0.15)

        # Collect contacts after scroll
        current = collect_chat_elements(ax_app)
        current_names = list(current.keys())
        new_names = set(current_names) - set(all_results.keys())

        if new_names:
            all_results.update(current)
            same_bottom_count = 0
            logger.info(
                "Scroll %d DOWN: found %d NEW contacts (total: %d, first=%s, last=%s)",
                i + 1, len(new_names), len(all_results),
                current_names[0] if current_names else "None",
                current_names[-1] if current_names else "None",
            )
        else:
            # Check if the bottom of the visible list has changed
            curr_last_name = current_names[-1] if current_names else None
            if curr_last_name == prev_last_name:
                same_bottom_count += 1
                logger.debug(
                    "Scroll %d DOWN: no new contacts, bottom unchanged (%s), same_bottom_count=%d",
                    i + 1, curr_last_name, same_bottom_count,
                )
            else:
                same_bottom_count = 0
                prev_last_name = curr_last_name
                logger.debug(
                    "Scroll %d DOWN: no new contacts but bottom changed to %s",
                    i + 1, curr_last_name,
                )

        # Stop when we've scrolled past the bottom with no new contacts
        if same_bottom_count >= max_same_bottom:
            logger.info(
                "Reached BOTTOM after %d scrolls DOWN; total contacts: %d",
                i + 1, len(all_results),
            )
            break

    # Final pass: collect any remaining visible contacts
    final = collect_chat_elements(ax_app)
    final_new = set(final.keys()) - set(all_results.keys())
    if final_new:
        all_results.update(final)
        logger.info("Final pass: found %d additional contacts (total: %d)", len(final_new), len(all_results))

    logger.info("Final collection: %d contacts after scrolling", len(all_results))
    return all_results


def find_chat_element_by_name(ax_app, chat_name: str):
    """
    Find a chat element whose name matches the given chat name exactly
    (case-sensitive and case-insensitive match are both attempted).
    """
    chat_elements = collect_chat_elements(ax_app)
    if chat_name in chat_elements:
        return chat_elements[chat_name]

    lowered = {name.lower(): el for name, el in chat_elements.items()}
    match = lowered.get(chat_name.lower())
    if match is not None:
        return match
    return None


def scroll_sidebar_and_find_chat(
    ax_app,
    chat_name: str,
    max_scrolls: int = 60,
) -> Any | None:
    """
    Scroll through the WeChat sidebar session list looking for a specific chat.

    This is designed for batch processing where the target contact may be
    scrolled off-screen. It:
    1. Checks if the contact is already visible
    2. If not, scrolls the sidebar from current position downwards, looking for the target
    3. If still not found, scrolls back to top and scrolls down again
    4. Returns the element if found, None otherwise

    Args:
        ax_app: WeChat accessibility element.
        chat_name: The exact name of the contact to find.
        max_scrolls: Maximum number of scroll attempts in each direction.

    Returns:
        The accessibility element for the contact, or None if not found.
    """
    logger.info("[SCROLL-FIND] ===== Searching sidebar for chat=%r =====", chat_name)

    # Quick check: is it already visible?
    initial_names = _visible_chat_names(ax_app)
    logger.info(
        "[SCROLL-FIND] Initial viewport: %d chats visible, first=%r last=%r",
        len(initial_names),
        initial_names[0] if initial_names else None,
        initial_names[-1] if initial_names else None,
    )
    element = find_chat_element_by_name(ax_app, chat_name)
    if element is not None:
        logger.info("[SCROLL-FIND] ✓ Found %r in initial viewport (no scrolling needed)", chat_name)
        return element

    # Set up scrolling
    center = _get_sidebar_scroll_center(ax_app)
    if center is None:
        logger.warning("[SCROLL-FIND] ✗ No scroll center found for sidebar")
        return None

    logger.info("[SCROLL-FIND] Scroll center=(%.1f, %.1f)", center[0], center[1])
    _hover_sidebar(center)
    time.sleep(0.2)

    chat_name_lower = chat_name.lower()

    # Phase 0: Aggressively scroll to the TOP so we have a known starting point.
    # Use a large positive delta repeatedly until the viewport stops changing.
    logger.info("[SCROLL-FIND] Phase 0: scrolling to TOP of sidebar")
    prev_first = None
    stable = 0
    for i in range(max_scrolls):
        post_scroll(center, 20)  # Large positive = scroll up fast
        time.sleep(0.08)
        names = _visible_chat_names(ax_app)
        curr_first = names[0] if names else None
        if curr_first == prev_first:
            stable += 1
            if stable >= 3:
                logger.info(
                    "[SCROLL-FIND] Reached top after %d scrolls, top=%r",
                    i + 1,
                    curr_first,
                )
                break
        else:
            stable = 0
            prev_first = curr_first
        # Check if we found it during the upward scroll
        element = find_chat_element_by_name(ax_app, chat_name)
        if element is not None:
            logger.info(
                "[SCROLL-FIND] ✓ Found %r while scrolling UP (scroll #%d)",
                chat_name,
                i + 1,
            )
            return element

    # Phase 1: Scroll DOWN from top, scanning every viewport for the target
    logger.info("[SCROLL-FIND] Phase 1: scanning DOWN from top for %r", chat_name)
    prev_last = None
    same_bottom_count = 0
    for i in range(max_scrolls):
        element = find_chat_element_by_name(ax_app, chat_name)
        if element is not None:
            logger.info(
                "[SCROLL-FIND] ✓ Found %r after %d downward scrolls",
                chat_name,
                i,
            )
            return element

        names = _visible_chat_names(ax_app)
        curr_last = names[-1] if names else None
        if i % 5 == 0:
            logger.info(
                "[SCROLL-FIND] Scan #%d: %d visible, first=%r last=%r",
                i,
                len(names),
                names[0] if names else None,
                curr_last,
            )

        post_scroll(center, -10)
        time.sleep(0.12)

        # Detect when we've hit the bottom
        if curr_last == prev_last:
            same_bottom_count += 1
            if same_bottom_count >= 4:
                logger.info(
                    "[SCROLL-FIND] Reached bottom after scan #%d (last=%r stable)",
                    i,
                    curr_last,
                )
                break
        else:
            same_bottom_count = 0
            prev_last = curr_last

    logger.warning(
        "[SCROLL-FIND] ✗ %r NOT FOUND after scanning entire sidebar",
        chat_name,
    )
    return None


def find_next_in_sidebar(
    ax_app,
    target_names: list[str],
    max_scrolls: int = 200,
) -> tuple[str | None, Any | None]:
    """
    Scroll the WeChat sidebar DOWNWARD from its current position, looking
    for any of `target_names`. Returns as soon as one of them becomes
    visible — the scrolling naturally PAUSES here so the caller can
    perform work (click, fetch messages, run agent) and then call this
    function again to continue scrolling from wherever the sidebar is.

    Does NOT scroll to the top first; it assumes the caller has either
    started the batch at the top (via a user-guided countdown) or is
    resuming after a previous find_next_in_sidebar call.

    Args:
        ax_app: WeChat accessibility element.
        target_names: Set of chat names we're still looking for.
        max_scrolls: Safety bound on downward scroll events before giving
            up (interpreted as "bottom reached").

    Returns:
        (matched_name, element) where matched_name is the canonical
        target name whose element became visible, or (None, None) if
        we reached the bottom without finding any.
    """
    logger.info(
        "[NAVIGATE-NEXT] ===== Scrolling DOWN for next target among %d candidates =====",
        len(target_names),
    )
    logger.info("[NAVIGATE-NEXT] remaining targets=%r", target_names)

    remaining_set = set(target_names)
    lowered = {n.lower(): n for n in remaining_set}

    def _first_visible_match():
        """Return (canonical_name, element) of the top-most visible target, else (None, None)."""
        visible = collect_chat_elements(ax_app)
        best: tuple[str, Any, float] | None = None
        for name, el in visible.items():
            canonical = None
            if name in remaining_set:
                canonical = name
            elif name.lower() in lowered:
                canonical = lowered[name.lower()]
            if canonical is None:
                continue
            pos = ax_get(el, kAXPositionAttribute)
            point = axvalue_to_point(pos)
            y = float(point[1]) if point is not None else 0.0
            if best is None or y < best[2]:
                best = (canonical, el, y)
        if best is None:
            return None, None
        return best[0], best[1]

    # First check the current viewport without any scrolling.
    initial_names = _visible_chat_names(ax_app)
    logger.info(
        "[NAVIGATE-NEXT] Current viewport: %d chats visible (first=%r last=%r)",
        len(initial_names),
        initial_names[0] if initial_names else None,
        initial_names[-1] if initial_names else None,
    )
    name, el = _first_visible_match()
    if name is not None:
        logger.info(
            "[NAVIGATE-NEXT] ✓ %r already visible in current viewport — no scroll needed",
            name,
        )
        return name, el

    center = _get_sidebar_scroll_center(ax_app)
    if center is None:
        logger.warning("[NAVIGATE-NEXT] ✗ Could not determine sidebar scroll center")
        return None, None

    _hover_sidebar(center)
    time.sleep(0.15)

    prev_last: str | None = None
    same_bottom_count = 0

    for i in range(max_scrolls):
        # Small downward scroll (negative delta in macOS scroll events)
        post_scroll(center, -5)
        time.sleep(0.15)

        name, el = _first_visible_match()
        if name is not None:
            logger.info(
                "[NAVIGATE-NEXT] ✓ Scroll #%d: %r became visible — PAUSING scroll here",
                i + 1,
                name,
            )
            return name, el

        names_now = _visible_chat_names(ax_app)
        curr_last = names_now[-1] if names_now else None
        if i % 10 == 0:
            logger.info(
                "[NAVIGATE-NEXT] Scroll #%d: %d visible, last=%r, still-looking-for=%r",
                i + 1,
                len(names_now),
                curr_last,
                sorted(remaining_set),
            )

        # Bottom detection: viewport hasn't advanced for several scrolls
        if curr_last == prev_last:
            same_bottom_count += 1
            if same_bottom_count >= 5:
                logger.info(
                    "[NAVIGATE-NEXT] ✗ Reached sidebar BOTTOM at scroll #%d (last=%r stable); "
                    "none of %r encountered",
                    i + 1,
                    curr_last,
                    sorted(remaining_set),
                )
                return None, None
        else:
            same_bottom_count = 0
            prev_last = curr_last

    logger.warning(
        "[NAVIGATE-NEXT] ✗ Exhausted max_scrolls=%d without finding target or bottom",
        max_scrolls,
    )
    return None, None


def scroll_down_and_process_batch(
    ax_app,
    target_names: list[str],
    on_match: Callable[[str, Any], None],
    max_scrolls: int = 200,
) -> dict[str, bool]:
    """
    Single top-to-bottom pass through the WeChat sidebar that processes each
    target contact in the order they appear visually.

    The caller is expected to have already scrolled the sidebar to the top
    (mimicking the user-guided contact-fetch UX). This function then
    slowly scrolls DOWN, and whenever one of the `target_names` becomes
    visible it invokes `on_match(name, element)`. After `on_match` returns
    we continue scrolling until the next target appears or the sidebar
    bottom is reached.

    Args:
        ax_app: WeChat accessibility element.
        target_names: List of chat/contact names to process.
        on_match: Callback invoked with (chat_name, element) when a target
            becomes visible. The callback typically clicks the element,
            triggers the agent workflow, and returns when done.
        max_scrolls: Safety bound on how many downward scroll events to
            emit in total.

    Returns:
        Mapping of target name to True (processed) / False (not found).
    """
    logger.info(
        "[BATCH-SCROLL] ===== Starting top-down batch scan for %d targets =====",
        len(target_names),
    )
    logger.info("[BATCH-SCROLL] targets=%r", target_names)

    remaining = {name for name in target_names}
    status: dict[str, bool] = {name: False for name in target_names}

    def _visible_targets_in_order() -> list[tuple[str, Any]]:
        """Return (name, element) for any target currently in the viewport,
        ordered by vertical position (top to bottom)."""
        visible = collect_chat_elements(ax_app)
        lowered = {n.lower(): n for n in remaining}
        hits: list[tuple[str, Any, float]] = []
        for name, el in visible.items():
            canonical = None
            if name in remaining:
                canonical = name
            elif name.lower() in lowered:
                canonical = lowered[name.lower()]
            if canonical is None:
                continue
            pos = ax_get(el, kAXPositionAttribute)
            point = axvalue_to_point(pos)
            y = point[1] if point is not None else 0.0
            hits.append((canonical, el, float(y)))
        hits.sort(key=lambda t: t[2])
        return [(n, e) for n, e, _ in hits]

    # Process anything already visible in the initial viewport first
    for name, el in _visible_targets_in_order():
        if name not in remaining:
            continue
        logger.info("[BATCH-SCROLL] ★ Found %r in initial viewport, invoking callback", name)
        try:
            on_match(name, el)
            status[name] = True
        except Exception as exc:
            logger.exception("[BATCH-SCROLL] on_match(%r) raised: %s", name, exc)
        remaining.discard(name)

    if not remaining:
        logger.info("[BATCH-SCROLL] All targets processed from initial viewport")
        return status

    center = _get_sidebar_scroll_center(ax_app)
    if center is None:
        logger.warning("[BATCH-SCROLL] No scroll center; cannot scroll")
        return status

    _hover_sidebar(center)
    time.sleep(0.2)

    prev_last = None
    same_bottom_count = 0

    for i in range(max_scrolls):
        if not remaining:
            logger.info("[BATCH-SCROLL] ✓ All %d targets processed", len(target_names))
            break

        # Scroll down slightly so new contacts become visible
        post_scroll(center, -5)
        time.sleep(0.15)

        # After each small scroll, check the viewport for any matches
        matches = _visible_targets_in_order()
        if matches:
            for name, el in matches:
                if name not in remaining:
                    continue
                logger.info(
                    "[BATCH-SCROLL] ★ Scroll #%d: %r became visible, invoking callback",
                    i,
                    name,
                )
                try:
                    on_match(name, el)
                    status[name] = True
                except Exception as exc:
                    logger.exception(
                        "[BATCH-SCROLL] on_match(%r) raised: %s", name, exc
                    )
                remaining.discard(name)
                # After the callback WeChat may have navigated away; re-hover
                # the sidebar so subsequent scroll events still route there.
                _hover_sidebar(center)
                time.sleep(0.2)

        # Periodic progress log and bottom detection
        names_now = _visible_chat_names(ax_app)
        curr_last = names_now[-1] if names_now else None
        if i % 10 == 0:
            logger.info(
                "[BATCH-SCROLL] Scroll #%d: %d visible (last=%r), remaining=%d %r",
                i,
                len(names_now),
                curr_last,
                len(remaining),
                sorted(remaining),
            )
        if curr_last == prev_last:
            same_bottom_count += 1
            if same_bottom_count >= 5:
                logger.info(
                    "[BATCH-SCROLL] Reached bottom at scroll #%d (last=%r), %d targets not found",
                    i,
                    curr_last,
                    len(remaining),
                )
                break
        else:
            same_bottom_count = 0
            prev_last = curr_last

    if remaining:
        logger.warning(
            "[BATCH-SCROLL] ✗ Did not find %d target(s): %r",
            len(remaining),
            sorted(remaining),
        )

    return status


def send_key_with_modifiers(keycode: int, flags: int):
    event_down = CGEventCreateKeyboardEvent(None, keycode, True)
    CGEventSetFlags(event_down, flags)
    event_up = CGEventCreateKeyboardEvent(None, keycode, False)
    CGEventSetFlags(event_up, flags)
    CGEventPost(kCGHIDEventTap, event_down)
    CGEventPost(kCGHIDEventTap, event_up)


def click_element_center(element) -> None:
    """
    Synthesize a left mouse click at the visual center of the element.
    """
    pos_ref = ax_get(element, kAXPositionAttribute)
    size_ref = ax_get(element, kAXSizeAttribute)
    point = axvalue_to_point(pos_ref)
    size = axvalue_to_size(size_ref)
    if point is None or size is None:
        raise RuntimeError("Failed to get bounds for element to click")

    x, y = point
    w, h = size
    cx = x + w / 2.0
    cy = y + h / 2.0

    event_down = CGEventCreateMouseEvent(
        None, kCGEventLeftMouseDown, CGPoint(cx, cy), 0
    )
    event_up = CGEventCreateMouseEvent(None, kCGEventLeftMouseUp, CGPoint(cx, cy), 0)
    CGEventPost(kCGHIDEventTap, event_down)
    CGEventPost(kCGHIDEventTap, event_up)


def long_press_element_center(element, hold_seconds: float = 2.2) -> None:
    """
    Synthesize a long left mouse press at the visual center of the
    given element.
    """
    pos_ref = ax_get(element, kAXPositionAttribute)
    size_ref = ax_get(element, kAXSizeAttribute)
    point = axvalue_to_point(pos_ref)
    size = axvalue_to_size(size_ref)
    if point is None or size is None:
        raise RuntimeError("Failed to get bounds for element to long-press")

    x, y = point
    w, h = size
    cx = x + w / 2.0
    cy = y + h / 2.0

    event_down = CGEventCreateMouseEvent(
        None, kCGEventLeftMouseDown, CGPoint(cx, cy), 0
    )
    CGEventPost(kCGHIDEventTap, event_down)
    try:
        time.sleep(max(0.0, hold_seconds))
    finally:
        event_up = CGEventCreateMouseEvent(
            None, kCGEventLeftMouseUp, CGPoint(cx, cy), 0
        )
        CGEventPost(kCGHIDEventTap, event_up)


def find_search_field(ax_app):
    def is_search(el, role, title, identifier):
        return role == kAXTextAreaRole and title == "Search"

    search = dfs(ax_app, is_search)
    if search is None:
        raise RuntimeError(
            "Could not find WeChat search text field via Accessibility API"
        )
    return search


def focus_and_type_search(ax_app, text: str):
    """
    Focus the WeChat sidebar search field and type the given text using
    Command+A and Command+V
    """
    logger.info("[SEARCH] focus_and_type_search called with text='%s'", text)
    search = find_search_field(ax_app)
    logger.info("[SEARCH] Found search field, focusing...")

    AXUIElementPerformAction(search, kAXRaiseAction)

    # Clear any existing value via AX (best effort).
    err = AXUIElementSetAttributeValue(search, kAXValueAttribute, "")
    if err != 0:
        logger.debug("Failed to clear search field via AX (err=%s)", err)

    pb = AppKit.NSPasteboard.generalPasteboard()
    pb.clearContents()
    pb.setString_forType_(text, AppKit.NSPasteboardTypeString)

    time.sleep(0.1)

    keycode_a = 0  # US keyboard 'A'
    keycode_v = 9  # US keyboard 'V'
    logger.info("[SEARCH] Typing search query via Cmd+A, Cmd+V...")
    send_key_with_modifiers(keycode_a, kCGEventFlagMaskCommand)
    time.sleep(0.05)
    send_key_with_modifiers(keycode_v, kCGEventFlagMaskCommand)
    
    # Wait for search results to populate
    logger.info("[SEARCH] Waiting for search results to populate...")
    time.sleep(1.5)


def open_chat_via_search_return(chat_name: str) -> bool:
    """
    Simple, reliable search-based navigation:
    1. Focus and type `chat_name` into the WeChat search field
    2. Press Return key to select the top search result
    3. Verify the opened chat matches `chat_name`

    Returns True iff navigation succeeded.
    """
    logger.info("[SEARCH-RETURN] ===== Opening chat via search+Return: %r =====", chat_name)
    ax_app = get_wechat_ax_app()

    try:
        focus_and_type_search(ax_app, chat_name)
    except Exception as exc:
        logger.warning("[SEARCH-RETURN] ✗ focus_and_type_search failed: %s", exc)
        return False

    # Give WeChat time to populate results under the search bar
    time.sleep(0.6)

    # Keycode 36 = Return. Pressing Return on the search field selects the
    # top result card immediately below the search bar.
    logger.info("[SEARCH-RETURN] Pressing Return to open top search result")
    post_key(36)
    time.sleep(0.6)

    # Verify we actually landed on the right chat
    current = get_current_chat_name()
    logger.info(
        "[SEARCH-RETURN] After Return: current_chat=%r target=%r match=%s",
        current,
        chat_name,
        current == chat_name,
    )
    if current is None:
        return False
    if current == chat_name:
        return True
    # Accept case-insensitive or normalized match
    if current.strip().lower() == chat_name.strip().lower():
        return True
    return False


def open_chat_for_contact(chat_name: str, skip_search: bool = False) -> dict[str, Any] | None:
    """
    Open a chat for a given name (contact or group).

    First, search in the left sidebar session list. If found, click it.
    If not, type the name into the global search field and inspect the
    search results:
    - Prefer an exact match under the "Contacts" section.
    - Otherwise, prefer an exact match under the "Group Chats" section.
    - If no exact match is visible, expand "View All" for Contacts and
      Group Chats (if present) and scroll through results, looking for
      an exact match while explicitly ignoring the "Chat History", "Official Accounts", "Internet search results", and "More" sections.

    If no exact match can be found, this function does **not** fall back
    to the top search result. Instead, it returns a dict of the form:

    {
        "error": "<LLM-friendly message>",
        "chat_name": "<original chat_name>",
        "candidates": {
            "contacts": [... up to 15 names ...],
            "group_chats": [... up to 15 names ...],
        },
    }

    Callers can use this to ask the LLM to choose a more specific target.

    Args:
        chat_name: The name of the contact or group chat to open.
        skip_search: If True, skip the global search fallback and return
            an error dict immediately if the contact is not in the sidebar.
            Use this when the caller already knows the contact exists and
            wants to avoid the fragile Accessibility API search.
    """
    logger.info("Opening chat for name: %s (skip_search=%s)", chat_name, skip_search)
    ax_app = get_wechat_ax_app()

    # Step 1: Quick check — is the chat already visible in the current viewport?
    element = find_chat_element_by_name(ax_app, chat_name)
    if element is not None:
        logger.info("Found chat in current sidebar viewport, clicking center")
        click_element_center(element)
        time.sleep(0.3)
        return

    # Step 2: Actively scroll the sidebar (top → bottom) to find the chat.
    # This is critical after a batch run where the sidebar is scrolled down
    # and the target contact may be off-screen above the viewport.
    logger.info("Chat not in current viewport, scrolling sidebar to find %r", chat_name)
    element = scroll_sidebar_and_find_chat(ax_app, chat_name, max_scrolls=60)
    if element is not None:
        logger.info("Found %r via sidebar scroll, clicking center", chat_name)
        click_element_center(element)
        time.sleep(0.4)
        # Verify navigation landed on the right chat
        current = get_current_chat_name()
        if current == chat_name or (
            current and current.strip().lower() == chat_name.strip().lower()
        ):
            return None
        logger.warning(
            "After sidebar click, current=%r expected=%r; continuing to search fallback",
            current,
            chat_name,
        )

    # Step 3: Try the simple, reliable search+Return approach before falling
    # back to the fragile accessibility-based search result scanning.
    logger.info("Trying search+Return fallback for %r", chat_name)
    try:
        if open_chat_via_search_return(chat_name):
            logger.info("Opened %r via search+Return", chat_name)
            return None
    except Exception as exc:
        logger.warning("search+Return raised for %r: %s", chat_name, exc)

    if skip_search:
        logger.info(
            "Chat %r not found via sidebar scroll or search+Return, "
            "skip_search=True so not invoking deep search",
            chat_name,
        )
        return {
            "error": f"Contact '{chat_name}' not found in WeChat sidebar session list "
                     "after scrolling. The contact may not have a recent chat. "
                     "Open the chat in WeChat first, then retry.",
            "chat_name": chat_name,
            "candidates": {},
        }

    logger.info("Falling back to deep accessibility search for %r", chat_name)
    focus_and_type_search(ax_app, chat_name)
    time.sleep(1.0)

    try:
        found, candidates = _select_contact_from_search_results(ax_app, chat_name)
        if found:
            logger.info("Opened chat for %s via search results", chat_name)
            time.sleep(0.4)
            return None

        logger.info(
            "Exact match for %s not found in Contacts/Group Chats search "
            "results; returning candidate names",
            chat_name,
        )
        error_msg = (
            "Could not find an exact match for the requested chat name in "
            "WeChat's Contacts or Group Chats search results. Returning "
            "related contact and group names so the LLM can choose a more "
            "specific chat to open."
        )
        logger.warning(
            "open_chat_for_contact(%s) returning candidates instead of "
            "opening a chat: %s",
            chat_name,
            error_msg,
        )
        return {
            "error": error_msg,
            "chat_name": chat_name,
            "candidates": candidates,
        }
    except Exception as exc:
        logger.exception(
            "Error while selecting chat %s from search results: %s",
            chat_name,
            exc,
        )
        raise


def get_search_list(ax_app, max_retries: int = 5, retry_delay: float = 0.5):
    """
    Return the AX list that contains global search results in the
    left sidebar (identifier: 'search_list').
    
    Args:
        ax_app: WeChat AX application element
        max_retries: Number of times to retry finding the search list
        retry_delay: Delay between retries in seconds
    """
    logger.info("[SEARCH] Attempting to find search_list via Accessibility API (max_retries=%d)...", max_retries)

    for attempt in range(max_retries):
        def is_search_list(el, role, title, identifier):
            logger.debug("[SEARCH] Attempt %d - Checking element: role=%s, identifier=%s", attempt + 1, role, identifier)
            return role == kAXListRole and identifier == "search_list"

        search_list = dfs(ax_app, is_search_list)
        if search_list is not None:
            logger.info("[SEARCH] ✓ Found search_list on attempt %d", attempt + 1)
            return search_list
        
        if attempt < max_retries - 1:
            logger.warning("[SEARCH] search_list not found on attempt %d, retrying in %.1fs...", attempt + 1, retry_delay)
            time.sleep(retry_delay)

    # Log all list elements found for debugging
    logger.warning("[SEARCH] search_list not found after %d attempts, logging all list elements...", max_retries)
    def log_all_lists(el, role, title, identifier):
        if role == kAXListRole:
            logger.warning("[SEARCH] Found list element: identifier=%s, title=%s", identifier, title)
        return False
    dfs(ax_app, log_all_lists)
    
    raise RuntimeError(
        "Could not find WeChat search results list via Accessibility API"
    )


@dataclass
class SearchEntry:
    element: Any
    text: str
    y: float


def _collect_search_entries(search_list) -> list[SearchEntry]:
    """
    Collect visible static-text entries from the search results list,
    including section headers, result cards and "View All"/"Collapse"
    rows. Entries are sorted by vertical (Y) position.
    """
    entries: list[SearchEntry] = []

    def walk(el):
        role = ax_get(el, kAXRoleAttribute)
        if role == kAXStaticTextRole:
            title = ax_get(el, kAXTitleAttribute)
            value = ax_get(el, kAXValueAttribute)
            text_obj = title if isinstance(title, str) and title else value
            if isinstance(text_obj, str):
                pos_ref = ax_get(el, kAXPositionAttribute)
                point = axvalue_to_point(pos_ref)
                y = point[1] if point is not None else 0.0
                entries.append(
                    SearchEntry(
                        element=el,
                        text=text_obj.strip(),
                        y=float(y),
                    )
                )

        children = ax_get(el, kAXChildrenAttribute) or []
        for child in children:
            walk(child)

    walk(search_list)
    entries.sort(key=lambda e: e.y)
    return entries


def _build_section_headers(entries: list[SearchEntry]) -> dict[str, float]:
    """
    Map known section titles ("Contacts", "Group Chats", "Chat History", "Official Accounts", "Internet search results", "More")
    to their vertical Y coordinate within the search list.
    """
    headers: dict[str, float] = {}
    for entry in entries:
        if entry.text in (
            "Contacts",
            "Group Chats",
            "Chat History",
            "Official Accounts",
            "Internet search results",
            "More",
        ):
            headers[entry.text] = entry.y
    return headers


def _classify_section(entry: SearchEntry, headers: dict[str, float]) -> str | None:
    """
    Given an entry and the Y positions of section headers, determine which
    section this entry belongs to by picking the last header above it.
    """
    section: str | None = None
    best_y = float("-inf")
    for title, header_y in headers.items():
        if header_y <= entry.y and header_y > best_y:
            section = title
            best_y = header_y
    return section


def _find_exact_match_in_entries(entries: list[SearchEntry], contact_name: str):
    """
    Look for an exact match in the current snapshot of search results.

    Preference order:
    - Exact match under "Contacts"
    - Exact match under "Group Chats"

    Entries classified as "Chat History", "Official Accounts", "Internet search results", or "More" are ignored.
    """
    target = contact_name.strip()
    headers = _build_section_headers(entries)

    contact_element = None
    group_element = None

    for entry in entries:
        if entry.text != target:
            continue
        section = _classify_section(entry, headers)
        if section == "Contacts" and contact_element is None:
            contact_element = entry.element
        elif section == "Group Chats" and group_element is None:
            group_element = entry.element

    if contact_element is not None:
        return contact_element
    if group_element is not None:
        return group_element
    return None


def _summarize_search_candidates(
    entries: list[SearchEntry],
) -> dict[str, list[str]]:
    """
    Summarize candidate names from search entries, grouped by section.

    Returns up to 15 unique names from each of:
    - "Contacts"
    - "Group Chats"

    Entries belonging to "Chat History", "Official Accounts", "Internet search results", or "More" are ignored.
    """
    headers = _build_section_headers(entries)
    contacts: list[str] = []
    group_chats: list[str] = []

    for entry in entries:
        # Skip section headers themselves.
        if entry.text in (
            "Contacts",
            "Group Chats",
            "Chat History",
            "Official Accounts",
            "Internet search results",
            "More",
        ):
            continue

        section = _classify_section(entry, headers)
        if section == "Contacts":
            if entry.text not in contacts:
                contacts.append(entry.text)
        elif section == "Group Chats":
            if entry.text not in group_chats:
                group_chats.append(entry.text)

    return {
        "contacts": contacts[:15],
        "group_chats": group_chats[:15],
    }


def _expand_section_if_needed(search_list, section_title: str) -> None:
    """
    If a "View All(...)" row exists for the given section title
    ("Contacts" or "Group Chats"), click its center to expand that section.
    """
    entries = _collect_search_entries(search_list)
    headers = _build_section_headers(entries)
    if section_title not in headers:
        return

    for entry in entries:
        if not entry.text.startswith("View All"):
            continue
        section = _classify_section(entry, headers)
        if section == section_title:
            logger.info("Expanding %s section via %r", section_title, entry.text)
            click_element_center(entry.element)
            time.sleep(0.3)
            return


def _select_contact_from_search_results(
    ax_app, contact_name: str
) -> tuple[bool, dict[str, list[str]]]:
    """
    Try to open a chat by selecting an exact match from the global
    search results list, preferring Contacts over Group Chats and
    ignoring the Chat History, Official Accounts, "Internet search results", and More sections.
    """
    search_list = get_search_list(ax_app)

    aggregated_contacts: set[str] = set()
    aggregated_groups: set[str] = set()

    def update_candidates(entries: list[SearchEntry]) -> None:
        partial = _summarize_search_candidates(entries)
        aggregated_contacts.update(partial["contacts"])
        aggregated_groups.update(partial["group_chats"])

    # First, inspect the initial compact search popover without scrolling.
    entries = _collect_search_entries(search_list)
    update_candidates(entries)
    element = _find_exact_match_in_entries(entries, contact_name)
    if element is not None:
        logger.info("Found exact match for %s in initial search results", contact_name)
        click_element_center(element)
        return True, {
            "contacts": list(aggregated_contacts)[:15],
            "group_chats": list(aggregated_groups)[:15],
        }

    # No exact match visible yet; expand Contacts and Group Chats if possible.
    _expand_section_if_needed(search_list, "Contacts")
    _expand_section_if_needed(search_list, "Group Chats")

    center = get_list_center(search_list)
    last_bottom_text = None
    stable = 0

    # Scroll through the expanded search list, looking for an
    # exact match under Contacts/Group Chats, while aggregating
    # candidate names from Contacts and Group Chats.
    for _ in range(80):
        entries = _collect_search_entries(search_list)
        update_candidates(entries)

        element = _find_exact_match_in_entries(entries, contact_name)
        if element is not None:
            logger.info(
                "Found exact match for %s while scrolling search results",
                contact_name,
            )
            click_element_center(element)
            return True, {
                "contacts": list(aggregated_contacts)[:15],
                "group_chats": list(aggregated_groups)[:15],
            }

        children = ax_get(search_list, kAXChildrenAttribute) or []
        texts: list[str] = []
        for child in children:
            txt = ax_get(child, kAXValueAttribute) or ax_get(child, kAXTitleAttribute)
            if isinstance(txt, str) and txt.strip():
                texts.append(txt)

        if not texts:
            break

        new_last = texts[-1]
        if new_last == last_bottom_text:
            stable += 1
            if stable >= 3:
                break
        else:
            last_bottom_text = new_last
            stable = 0

        # Negative delta scrolls downwards through the search results list.
        post_scroll(center, -80)
        time.sleep(0.1)

    return False, {
        "contacts": list(aggregated_contacts)[:15],
        "group_chats": list(aggregated_groups)[:15],
    }


def axvalue_to_point(ax_value):
    if ax_value is None or AXValueGetType(ax_value) != kAXValueCGPointType:
        return None
    ok, cg_point = AXValueGetValue(ax_value, kAXValueCGPointType, None)
    if not ok:
        return None
    return float(cg_point.x), float(cg_point.y)


def axvalue_to_size(ax_value):
    if ax_value is None or AXValueGetType(ax_value) != kAXValueCGSizeType:
        return None
    ok, cg_size = AXValueGetValue(ax_value, kAXValueCGSizeType, None)
    if not ok:
        return None
    return float(cg_size.width), float(cg_size.height)


def get_list_center(msg_list):
    """
    Compute the on-screen center point of the messages (or search) list,
    used as the target for scroll-wheel events.
    """
    pos_ref = ax_get(msg_list, kAXPositionAttribute)
    size_ref = ax_get(msg_list, kAXSizeAttribute)
    origin = axvalue_to_point(pos_ref)
    size = axvalue_to_size(size_ref)
    if origin is None or size is None:
        raise RuntimeError("Failed to get bounds for list element")

    x, y = origin
    w, h = size
    return x + w / 2.0, y + h / 2.0


def post_scroll(center, delta_lines: int) -> None:
    """
    Post a scroll-wheel event at the given screen position.

    On a standard macOS configuration:
    - Positive delta_lines scrolls towards older content (upwards in history).
    - Negative delta_lines scrolls towards newer content (downwards in history).
    """
    cx, cy = center
    event = CGEventCreateScrollWheelEvent(None, kCGScrollEventUnitLine, 1, delta_lines)
    CGEventSetLocation(event, CGPoint(cx, cy))
    CGEventPost(kCGHIDEventTap, event)


def post_key(keycode: int, modifiers: int = 0) -> None:
    """Post a keyboard event."""
    event_down = CGEventCreateKeyboardEvent(None, keycode, True)
    event_up = CGEventCreateKeyboardEvent(None, keycode, False)
    if modifiers:
        CGEventSetFlags(event_down, modifiers)
        CGEventSetFlags(event_up, modifiers)
    CGEventPost(kCGHIDEventTap, event_down)
    CGEventPost(kCGHIDEventTap, event_up)


def scroll_to_top_via_keyboard() -> None:
    """Scroll to top using Cmd+Home keyboard shortcut."""
    # Cmd + Home (keycode 115)
    post_key(115, kCGEventFlagMaskCommand)
    time.sleep(0.3)


def scroll_down_via_keyboard() -> None:
    """Scroll down using PageDown keyboard shortcut."""
    # PageDown (keycode 121)
    post_key(121)
    time.sleep(0.2)
