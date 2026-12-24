"""set_weather_place: somebody in the chat moves its weather alerts to another place ("天气提醒改成杭州的").

The model says which place is meant and roughly where it is; the coordinates come from the chat's own map
(features/maps) when it has one that knows the place, else they are the model's. The place goes to bot.db
(weather.set_place), not into the owner's config file, and gives way as soon as the panel changes the location.
"""
from ..core.log import log
from ..infra import reply_steps
from . import Ability, TurnContext, TurnContribution, chat_plugin_cfg, maps, register_reply_feature, weather
from .maps.common import meters_between

NEAR_METERS = 150_000  # a map's place this far from where the model puts it is another one of the same name


def _on(ctx: TurnContext) -> bool | None:
    """Where weather alerts are on; elsewhere there is nothing to say (和风天气 is already listed as off)."""
    return (chat_plugin_cfg(ctx.cfg, ctx.chat, "weather", resolved=ctx.profiles)["enabled"]
            and weather.PLUGIN.secrets_ready() and ctx.store is not None and not ctx.dry_run) or None


SPEC = {
    "type": "function", "name": "set_weather_place", "strict": True,
    "description": "有人明确要求把这里的天气提醒换成别的地方时调用。只改天气提醒查哪里，一个会话只有一个地方。",
    "parameters": {
        "type": "object", "additionalProperties": False, "required": ["place", "region", "in_china", "lat", "lon"],
        "properties": {
            "place": {"type": "string", "description": "地名，城市、区县或小区都行，如“杭州”“诸暨”“Boston”"},
            "region": {"type": "string", "description": "它在哪个省市（国内）或哪个州、国家（国外），如“浙江绍兴”“美国马萨诸塞”"},
            "in_china": {"type": "boolean", "description": "在中国大陆吗"},
            "lat": {"type": "number", "description": "大概的纬度，北纬为正"},
            "lon": {"type": "number", "description": "大概的经度，东经为正"},
        },
    },
}


class _WeatherPlaceFeature:
    id = "weather_place"
    order = 63
    abilities = (Ability("weather_place", "改天气提醒的位置", "改天气提醒查哪个地方", asked=True, on=_on,
                         tools=("set_weather_place",)),)

    def prepare_turn(self, ctx: TurnContext) -> TurnContribution:
        if not ctx.asked or not _on(ctx):
            return TurnContribution()

        def set_weather_place(place: str, region: str, in_china: bool, lat: float, lon: float):
            place, region, lat, lon = place.strip(), region.strip(), float(lat), float(lon)
            if not place or not (-90 <= lat <= 90 and -180 <= lon <= 180):
                return {"ok": False, "error": "没有改：要给出地名和大概的经纬度"}
            hits = maps.locate(ctx.cfg, ctx.chat, place, region, in_china, resolved=ctx.profiles)
            if hits:
                # the best match around there, not the nearest: that may be a shop named after the city
                hit = next((h for h in hits if meters_between(lat, lon, h["lat"], h["lon"]) <= NEAR_METERS), None)
                if hit is None:
                    return {"ok": False, "error": "没有改：地图上叫这个名字的都离你给的坐标很远。是其中一个就用它的坐标再调一次，"
                                                  "拿不准就问对方是哪里", "on_the_map": hits[:5]}
                area, lat, lon, by = hit["area"], hit["lat"], hit["lon"], "map"
            else:
                area, by = f"{region} {place}".strip(), "model"
            weather.set_place(ctx.cfg, ctx.store, ctx.chat, ctx.profiles,
                              {"name": place, "lat": round(lat, 4), "lon": round(lon, 4)})
            log(f"[{ctx.chat}] weather place set in the chat: {place} ({area}, {lat:.2f},{lon:.2f} by the {by})")
            return {"ok": True, "area": area}

        now = str(weather.place(ctx.cfg, ctx.store, ctx.chat, ctx.profiles).get("name") or "").strip()
        return TurnContribution(
            specs=[SPEC],
            handlers={"set_weather_place": reply_steps.label(
                set_weather_place, lambda a: {"name": f"改天气位置 {reply_steps.short(a.get('place'))}"},
                lambda res: res.get("area") or res.get("error") or "")},
            guide="有人要把天气提醒换成别的地方，就调用 set_weather_place，成功了再说改好了，并照返回的 area 说清是哪个省市或国家的，"
                  "好让对方发现不对。重名又看不出是哪个，先问清楚。",
            context=f"【天气提醒现在查的地方】{now}" if now else "",
        )


register_reply_feature(_WeatherPlaceFeature())
