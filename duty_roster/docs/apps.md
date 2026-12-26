# duty_roster/apps.py

This file defines the Django application configuration for the Duty Roster app.

---

## DutyRosterConfig

```python
class DutyRosterConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "duty_roster"

    def ready(self):
        ...  # imports duty_roster.signals (see below)
```

### Methods & Attributes
- **default_auto_field**: Sets the default type for auto-incrementing primary keys to `BigAutoField`.
- **name**: The full Python path to the app (used by Django for app registry).

### Purpose
- Registers the Duty Roster app with Django’s app registry.
- Ensures all models and signals in the app are properly discovered and initialized.

### Usage
- This config is referenced in `INSTALLED_APPS` in `settings.py` as `"duty_roster.apps.DutyRosterConfig"` (or simply `"duty_roster"`).
- `ready()` imports `duty_roster.signals` to connect the app's signal handlers, except when running `makemigrations`, `migrate`, `collectstatic` or `loaddata`.

---


## See Also
- [README (App Overview)](README.md)
- [Management Commands](management.md)
- [Views](views.md)
