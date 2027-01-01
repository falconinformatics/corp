"""Values shared by the server and its clients."""

DEFAULT_PORT = 8470
DISCOVERY_PORT = 47800
DISCOVERY_MAGIC = b"CORP_DISCOVER/1"
MDNS_TYPE = "_corp._tcp.local."

PRIORITIES = ("normal", "urgent", "critical")
ROLES = ("admin", "manager", "employee")
AVAILABILITY = ("available", "busy", "away", "dnd")

REQUEST_STATUSES = ("new", "acknowledged", "in_progress", "completed", "rejected", "cancelled")
OPEN_STATUSES = ("new", "acknowledged", "in_progress")
# What a request may move to from each status.
TRANSITIONS = {
    "new": ("acknowledged", "rejected", "cancelled"),
    "acknowledged": ("in_progress", "completed", "rejected", "cancelled"),
    "in_progress": ("completed", "rejected", "cancelled"),
    "completed": (),
    "rejected": (),
    "cancelled": (),
}

# Permission -> (description, roles holding it by default). Admins always hold all.
PERMISSIONS = {
    "message.direct": ("Message individual employees", ("manager", "employee")),
    "message.group": ("Create groups and message teams or lists", ("manager", "employee")),
    "message.department": ("Message their own department", ("manager", "employee")),
    "message.any_department": ("Message any department", ("manager", "employee")),
    "message.office": ("Post in the office-wide conversation", ("manager",)),
    "channel.create": ("Create communication channels", ("manager",)),
    "announce.department": ("Announce to their own department", ("manager",)),
    "announce.office": ("Announce to any department or the whole office", ("manager",)),
    "priority.critical": ("Send critical-priority items", ("manager",)),
    "request.create": ("Create requests", ("manager", "employee")),
    "request.manage_department": ("Manage every request in their department", ("manager",)),
}

# Organisation settings an administrator can change at run time.
DEFAULT_SETTINGS = {
    "organisation_name": "CORP",
    "permissions": {
        role: sorted(p for p, (_, roles) in PERMISSIONS.items() if role in roles)
        for role in ("manager", "employee")
    },
    "allow_self_registration": False,
    "require_device_approval": False,
    "wall_requests": "department",  # off | flagged | department | all
    "moderation_enabled": True,
    "moderation_languages": ["en", "es", "fr", "de", "hi"],
    "moderation_mode": "mask",  # mask | remove
    "moderation_replacement": "*",
    "moderation_block_severe": True,
    "moderation_repeat_limit": 5,  # 0 disables blocking for repetition
    "moderation_repeat_window_minutes": 60,
    "pending_reminder_minutes": 30,  # 0 disables
    "retention_messages_days": 0,  # 0 keeps for ever
    "retention_requests_days": 0,
    "retention_notifications_days": 90,
    "retention_audit_days": 365,
    "retention_moderation_days": 365,
    "backup_interval_hours": 24,  # 0 disables
    "backup_keep": 14,
}

DEFAULT_PREFERENCES = {
    "messages": True,
    "requests": True,
    "announcements": True,
    "reminders": True,
    "desktop": True,
    "sound": True,
    "min_priority": "normal",
}

WALL_LAYOUTS = ("split", "focus", "board", "ticker")
DEFAULT_DISPLAY = {
    "layout": "split",
    "theme": "dark",
    "duration": 12,
    "department_ids": [],
    "show_requests": True,
    "show_ticker": True,
    "show_clock": True,
    "ticker_speed": 90,
    "text_scale": 1.0,
    "screen_index": 0,
    "screen_count": 1,
}
