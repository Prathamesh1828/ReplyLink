from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, HTTPException, Depends
from app.services.supabase_service import supabase
from app.core.dependencies import get_current_user

router = APIRouter(
    prefix="/api/dashboard",
    tags=["Dashboard"]
)


@router.get("/stats")
async def get_dashboard_stats(user_id: str = Depends(get_current_user)):
    """Returns top-level aggregate statistics for the dashboard."""
    try:
        automations = supabase.table("automations").select("id, runs_count, clicks_count").eq("user_id", user_id).execute()
        rows = automations.data or []

        total_automations = len(rows)
        messages_sent = sum((a.get("runs_count") or 0) for a in rows)
        link_clicks = sum((a.get("clicks_count") or 0) for a in rows)

        conversations_started = 0
        auto_ids = [a["id"] for a in rows]
        if auto_ids:
            runs_res = (
                supabase.table("automation_runs")
                .select("username")
                .in_("automation_id", auto_ids)
                .execute()
            )
            unique_users = {r.get("username") for r in (runs_res.data or []) if r.get("username")}
            conversations_started = len(unique_users)

        return {
            "total_automations": total_automations,
            "messages_sent": messages_sent,
            "conversations_started": conversations_started,
            "link_clicks": link_clicks
        }
    except Exception as e:
        print(f"Error fetching stats: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/activity")
async def get_recent_activity(user_id: str = Depends(get_current_user)):
    """Returns the most recent automation runs for the activity feed."""
    try:
        autos_res = supabase.table("automations").select("id, name, automation_type").eq("user_id", user_id).execute()
        autos_map = {a["id"]: a for a in (autos_res.data or [])}

        if not autos_map:
            return []

        auto_ids = list(autos_map.keys())
        runs_res = supabase.table("automation_runs").select("*").in_("automation_id", auto_ids).order("created_at", desc=True).limit(10).execute()

        activities = []
        for run in (runs_res.data or []):
            auto = autos_map.get(run["automation_id"], {})
            activities.append({
                "id": run["id"],
                "automation_name": auto.get("name", "Unknown Automation"),
                "automation_type": auto.get("automation_type", "auto_dm_comments"),
                "status": run.get("status", "completed"),
                "created_at": run.get("created_at"),
                "username": run.get("username", "Unknown User"),
                "comment": run.get("comment", ""),
                "keyword": run.get("keyword", "")
            })

        return activities
    except Exception as e:
        print(f"Error fetching activity: {e}")
        return []


@router.get("/chart")
async def get_chart_data(user_id: str = Depends(get_current_user)):
    """Returns actual daily automation run counts over the last 7 UTC days."""
    try:
        today = datetime.now(timezone.utc).date()
        start_date = today - timedelta(days=6)
        day_counts = {
            (start_date + timedelta(days=offset)).isoformat(): 0
            for offset in range(7)
        }

        autos_res = supabase.table("automations").select("id").eq("user_id", user_id).execute()
        auto_ids = [a["id"] for a in (autos_res.data or [])]

        if auto_ids:
            start_iso = f"{start_date.isoformat()}T00:00:00+00:00"
            runs_res = (
                supabase.table("automation_runs")
                .select("created_at")
                .in_("automation_id", auto_ids)
                .gte("created_at", start_iso)
                .execute()
            )
            for run in (runs_res.data or []):
                created_at = str(run.get("created_at") or "")
                date_key = created_at[:10]
                if date_key in day_counts:
                    day_counts[date_key] += 1

        data = []
        for offset in range(7):
            day = start_date + timedelta(days=offset)
            data.append({
                "name": day.strftime("%b %d"),
                "total": day_counts[day.isoformat()],
            })
        return data
    except Exception as e:
        print(f"Error fetching chart data: {e}")
        return []
