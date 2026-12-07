"""Saved interview sessions and The Attic (recycle bin), where deleted chapters and sessions wait."""

import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from state import chat_store, history_store, recycle_bin_store

logger = logging.getLogger("vettly.history")
router = APIRouter()


@router.get("/api/history")
async def get_history():
    """Get all saved interview sessions."""
    return {
        "status": "success",
        "sessions": history_store.get_all(),
        "count": history_store.count,
    }


@router.delete("/api/history/{session_id}")
async def delete_history(session_id: str):
    """Soft delete an interview session into the Recycle Bin."""
    target_session = history_store.get_session(session_id)
    if target_session:
        recycle_bin_store.trash_session(target_session)
        history_store.delete_session(session_id)
        return {"status": "success", "message": f"Session {session_id} moved to Recycle Bin"}
    return JSONResponse(status_code=404, content={"error": "Session not found"})


@router.delete("/api/history")
async def clear_history():
    """Soft delete all interview sessions into the Recycle Bin."""
    all_sessions = history_store.get_all()
    for s in all_sessions:
        recycle_bin_store.trash_session(s)
    history_store.clear()
    return {"status": "success", "message": f"Moved {len(all_sessions)} sessions to Recycle Bin"}


# ─── Recycle Bin Endpoints ─────────────────────────────────────


@router.get("/api/recycle-bin")
async def get_recycle_bin():
    """Get all items in the Recycle Bin (sessions and chats)."""
    return {
        "status": "success",
        "data": recycle_bin_store.get_all(),
    }


class RecycleActionRequest(BaseModel):
    item_type: str  # 'session' or 'chat'
    id: str


@router.post("/api/recycle-bin/restore")
async def restore_recycle_bin_item(req: RecycleActionRequest):
    """Restore an item from the recycle bin back to active store."""
    try:
        if req.item_type == "session":
            restored = recycle_bin_store.restore_session(req.id)
            if restored:
                history_store.upsert_session(restored)
                return {"status": "success", "message": "Session restored successfully", "session": restored}
            return JSONResponse(status_code=404, content={"error": "Session not found in Recycle Bin"})
        elif req.item_type == "chat":
            item = recycle_bin_store.take_chat_item(req.id)
            if item is None:
                return JSONResponse(status_code=404, content={"error": "Chat not found in The Attic"})
            if item.get("chapter"):  # a whole chapter goes back into the register, opened
                ch = chat_store.restore(item["chapter"])
                return {"status": "success", "message": "Chapter restored to your register", "chapter": ch}
            msgs = item.get("messages", [])  # an older batch of messages becomes a chapter of its own
            ch = chat_store.restore(
                {"id": item.get("id", "ch_restored"), "title": "Restored conversation", "messages": msgs}
            )
            return {"status": "success", "message": f"Restored {len(msgs)} messages as a chapter", "chapter": ch}
        return JSONResponse(status_code=400, content={"error": "Invalid item_type"})
    except Exception as e:
        logger.error(f"Recycle restore error: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.post("/api/recycle-bin/delete")
async def delete_recycle_bin_item(req: RecycleActionRequest):
    """Permanently delete an item from the recycle bin."""
    try:
        success = recycle_bin_store.delete_item(req.item_type, req.id)
        if success:
            return {"status": "success", "message": f"{req.item_type.capitalize()} permanently deleted"}
        return JSONResponse(status_code=404, content={"error": "Item not found in Recycle Bin"})
    except Exception as e:
        logger.error(f"Recycle delete error: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.post("/api/recycle-bin/empty")
async def empty_recycle_bin():
    """Permanently empty the entire Recycle Bin. ONLY called on explicit user action."""
    try:
        recycle_bin_store.empty_all()
        return {"status": "success", "message": "Recycle Bin completely emptied"}
    except Exception as e:
        logger.error(f"Recycle empty error: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})
