# Home Assistant integration patch: `hellofresh.get_boxes`

This app reads your box through a `hellofresh.get_boxes` service on the
[`pantherale0/ha-hellofresh`](https://github.com/pantherale0/ha-hellofresh)
integration. As of this writing that service isn't registered in the integration,
so you need a small patch.

## Why

The integration's `sensor.*_selected_meals` is built only from the **past-deliveries**
feed. For an upcoming box that HelloFresh has **auto-preset** ("chef's choice") but
not yet delivered, that feed is empty — so the sensor reports zero meals even though
the box is full.

The library already has `HelloFreshClient.get_meals_for_week_offset(offset)`, which
returns the *actually selected* meals for a delivery week (offset `0` = the current
box, `1` = next week). There's even a dormant handler (`service_actions/get_boxes.py`)
for it — it was just never registered, and it called a method the HA-facing client
wrapper didn't expose. This patch fixes both.

> ⚠️ Custom-integration files are overwritten when the integration updates. Re-apply
> this patch (or, better, help upstream it) after upgrading `ha-hellofresh`.

## The changes

Four files under `custom_components/hellofresh/`. Unified diffs are in
[`integration-patch/`](integration-patch/):

| File | Change |
| --- | --- |
| `api/client.py` | Add `async_get_meals_for_week_offset()` proxy to the client wrapper |
| `service_actions/get_boxes.py` | Point the handler at the new wrapper method |
| `service_actions/__init__.py` | Register the `get_boxes` service (with an `offset` field) |
| `services.yaml` | Describe the `get_boxes` service for the UI |

### 1. `api/client.py` — expose the method on the wrapper

Add alongside the other `async_*` methods:

```python
    async def async_get_meals_for_week_offset(self, offset: int = 0) -> list[Any]:
        """Fetch the selected meals (the box) for a delivery-week offset.

        Offset 0 is the box arriving now (latest locked week); positive
        offsets move forward one ISO week at a time.
        """
        return await self._client.get_meals_for_week_offset(offset)
```

### 2. `service_actions/get_boxes.py` — call the wrapper method

```diff
-            lambda client: client.get_meals_for_week_offset(offset),
+            lambda client: client.async_get_meals_for_week_offset(offset),
```

### 3. `service_actions/__init__.py` — register the service

Import the handler, add a schema with an optional `offset`, and register it with
`SupportsResponse.ONLY` (see the full diff). The service returns:

```json
{ "boxes": [ { "recipe": { "id": "...", "name": "...", "website_url": "...", "image_link": "..." }, "quantity": 1 } ] }
```

### 4. `services.yaml` — document it

Adds a `get_boxes` entry with an `offset` number field.

## Apply & reload

Copy the four changed files into `custom_components/hellofresh/`, back up the
originals first, then restart Home Assistant. Verify:

```bash
curl -s -H "Authorization: Bearer $HA_TOKEN" \
  -H "Content-Type: application/json" -d '{"offset":0}' \
  "$HA_BASE_URL/api/services/hellofresh/get_boxes?return_response"
```

You should get your current box's meals back. Public recipe URLs and images come
from `hellofresh.get_recipe` per recipe id (the menu objects omit them).
