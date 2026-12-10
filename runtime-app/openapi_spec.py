"""Describe the app routes exposed through a reserved Livepeer session."""

from urllib.parse import quote


STRING = {"type": "string"}
INTEGER = {"type": "integer"}
URI = {"type": "string", "format": "uri"}
SESSION_ERRORS = {
    "404": {"description": "Session or route not found"},
    "410": {"description": "Session ended or its lease expired"},
}


def object_schema(properties, *required):
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    return schema


def schema_ref(name):
    return {"$ref": f"#/components/schemas/{name}"}


def json_response(description, schema):
    return {"description": description, "content": {"application/json": {"schema": schema}}}


def submission(summary, description, schema, bad_request):
    return {"post": {
        "summary": summary,
        "description": description + " An identical resubmission returns the current job state.",
        "requestBody": {"required": True, "content": {"application/json": {"schema": schema}}},
        "responses": {
            "202": json_response("Submission accepted", schema_ref("SessionStatus")),
            "400": bad_request,
            "409": {"description": "The session already has a submission with different parameters"},
            **SESSION_ERRORS,
        },
    }}


def session_spec(title, results, schemas):
    status_responses = {
        "200": json_response("Current job state", schema_ref("SessionStatus")),
        **SESSION_ERRORS,
    }
    return {
        "openapi": "3.1.0",
        "info": {
            "title": title,
            "version": "1.0.0",
            "description": (
                "Reserve the matching offering through Livepeer Node first. Use the returned "
                "app_url as the server URL and keep sending heartbeats until the result and any "
                "artifacts have been collected. Release the reservation through Node when finished."
            ),
        },
        "servers": [{
            "url": "{app_url}",
            "variables": {"app_url": {
                "default": "https://node.example/apps/runner-id/session/session-id/app",
                "description": "The app_url from the reservation response, without a trailing slash.",
            }},
        }],
        "paths": {
            "/heartbeat": {"post": {
                "summary": "Renew the session lease",
                "responses": status_responses,
            }},
            "/status": {"get": {
                "summary": "Read the job state",
                "responses": status_responses,
            }},
            "/result": {"get": {
                "summary": "Collect the job result",
                "responses": {
                    "202": json_response("Result pending", schema_ref("SessionStatus")),
                    **SESSION_ERRORS,
                    **results,
                },
            }},
        },
        "components": {"schemas": {
            "SessionStatus": object_schema({
                "session_id": STRING,
                "state": {"enum": ["reserved", "submitting", "running", "completed", "failed", "released"]},
                "progress": {"type": "object"},
                "result_url": {
                    "type": "string", "format": "uri-reference",
                    "description": "Append this path to app_url after removing its trailing slash.",
                },
                "content_type": STRING,
            }, "session_id", "state"),
            **schemas,
        }},
    }


def events_spec():
    return {"get": {
        "summary": "Stream job progress",
        "responses": {
            "200": {
                "description": (
                    "Server-sent events named progress, result-ready, error, released, and heartbeat. "
                    "Each event carries the current job state except heartbeat, which carries an empty object."
                ),
                "content": {"text/event-stream": {"schema": STRING}},
            },
            **SESSION_ERRORS,
        },
    }}


def fal_spec(models):
    error = schema_ref("FalError")
    result = object_schema({
        "model_id": STRING,
        "url": URI,
        "outputs": {"type": "array", "items": object_schema({"url": URI}, "url")},
        "draft_cache_url": URI,
        "seed": INTEGER,
        "text": STRING,
        "chunks": {"type": "array", "items": {}},
        "usage": {"type": "object"},
        "raw": {},
    }, "model_id")
    result["anyOf"] = [{"required": [field]} for field in ("url", "text")]
    spec = session_spec("Livepeer Fal app", {
        "200": {
            "description": "Generation result",
            "content": {"application/json": {"schema": schema_ref("FalResult")}, "application/octet-stream": {}},
        },
        "422": json_response("Provider validation or content policy refusal", error),
        "500": json_response("Job execution failed", error),
        "502": json_response("Provider or result error", error),
        "503": json_response("Provider queue start timed out", error),
    }, {
        "FalResult": result,
        "FalError": object_schema({
            "error": STRING,
            "model_id": STRING,
            "kind": STRING,
            "retryable": {"type": "boolean"},
            "provider_billable_units": STRING,
            "raw": {},
        }, "error"),
    })
    spec["paths"]["/generate"] = submission(
        "Submit a generation",
        "Send the model_id for the reserved offering and the provider inputs as top-level fields. "
        "The app maps source_url to the model's source input and applies catalog defaults and fixed arguments. "
        "See x-livepeer-offerings for model IDs, provider input documentation, and offering size limits.",
        object_schema({
            "model_id": {"type": "string", "pattern": r"\S"},
            "source_url": URI,
        }, "model_id"),
        {"description": "Invalid JSON, missing model_id, or model_id does not match the reserved offering"},
    )
    spec["paths"]["/generate"]["post"]["responses"]["413"] = {
        "description": "The request exceeds the reserved offering's size limit or its size could not be determined.",
    }
    spec["paths"]["/events"] = events_spec()
    offerings = {}
    for name, model in models.items():
        offering = {
            "model_id": model["model_id"],
            "input_docs": f"https://fal.ai/models/{quote(model['model_id'])}/api",
        }
        if "size_limit" in model:
            offering["size_limit"] = model["size_limit"]
        offerings[name] = offering
    spec["x-livepeer-offerings"] = offerings
    return spec


def daydream_cue_schema():
    seconds = {"type": "number", "minimum": 0}
    accent = object_schema({
        "at": seconds,
        "sound": {**STRING, "pattern": r"\S", "description": "Up to 80 characters after trimming."},
        "end": {**seconds, "description": "For a ranged sound, 0.5 to 30 seconds after at."},
        "level": {"enum": ["soft", "normal", "loud"], "default": "normal"},
        "shape": {"enum": ["hit", "swell"], "default": "hit"},
    }, "at", "sound")
    section = object_schema({
        "start": seconds,
        "end": seconds,
        "energy": {**INTEGER, "minimum": 1, "maximum": 5},
        "parts": {
            "type": "object",
            "propertyNames": {"enum": ["drums", "bass", "guitar", "keys", "other"]},
            "additionalProperties": {"enum": ["on", "quiet", "off"]},
        },
        "words": {**STRING, "maxLength": 160},
    }, "start", "end")
    hit = object_schema({"at": seconds, "strength": {"enum": ["soft", "hard"]}}, "at")
    tempo = {**INTEGER, "minimum": 60, "maximum": 200}
    return object_schema({
        "caption": {**STRING, "pattern": r"\S", "description": "Describe the music in up to 300 characters after trimming."},
        "accents": {"type": "array", "maxItems": 60, "items": accent,
                    "description": "Place up to 12 distinct sounds at times in seconds."},
        "sections": {"type": "array", "maxItems": 8, "items": section},
        "hits": {"type": "array", "items": hit, "description": "At most two hard hits."},
        "voice": {"type": "array", "items": {"type": "array", "items": seconds, "minItems": 2, "maxItems": 2}},
        "bpm_low": tempo,
        "bpm_high": {**tempo, "description": "8 to 20 BPM above bpm_low."},
        "key": {"type": ["string", "null"]},
        "ending": {"enum": ["button", "hold", "fade"], "default": "button"},
    }, "caption")


def daydream_spec():
    take = object_schema({
        "n": INTEGER,
        "seed": INTEGER,
        "duration": {"type": "number"},
        "mp3_url": URI,
        "wav_url": URI,
        "video_url": {**URI, "type": ["string", "null"]},
        "sounds_url": {**URI, "description": "Combined sound effects as FLAC, without the music."},
        "stems_ready": {"type": "boolean"},
        "stems": {"type": "object", "additionalProperties": URI},
    })
    cue_result = {"type": ["object", "null"], "description": "The cue sheet as rendered by Daydream."}
    song = object_schema({
        "id": STRING,
        "takes": {"type": "array", "minItems": 1, "items": take},
        "inputs": {"description": "Which inputs shaped the song, when reported by Daydream."},
        "cue": cue_result,
        "video": object_schema({"cue": cue_result}, "cue"),
        "sounds": {"type": "array", "items": object_schema({
            "sound": STRING, "seconds": {"type": "number"}, "wav_url": URI,
        })},
        "sounds_missing": {"type": "array", "items": STRING},
        "warnings": {"type": "array", "items": STRING},
    }, "takes")
    result = object_schema({"url": URI, "metadata": object_schema({"daydream": song}, "daydream")},
                           "url", "metadata")
    spec = session_spec("Livepeer Daydream Music app", {
        "200": json_response("Primary MP3 and take metadata", schema_ref("DaydreamResult")),
        "502": json_response("Daydream generation or collection failed. Do not automatically resubmit.",
                             object_schema({"error": STRING, "provider_status": INTEGER}, "error")),
    }, {"DaydreamResult": result, "DaydreamCue": daydream_cue_schema()})
    https = {**URI, "pattern": r"^[Hh][Tt][Tt][Pp][Ss]://"}
    picture = {**https, "description": "HTTPS download URL for a JPEG, PNG, GIF, or WebP up to 5 MB."}
    params = object_schema({
        "prompt": {**STRING, "pattern": r"\S", "description": "Describe the track in 1 to 400 characters after trimming."},
        "picture": {"oneOf": [picture, object_schema({"download_url": picture}, "download_url")]},
        "image_url": {**picture, "description": "Shorthand for picture.download_url."},
        "cue": schema_ref("DaydreamCue"),
        "video": {
            **object_schema({"url": https, "key": {**STRING, "pattern": r"\S"}}),
            "description": "Optional video up to two minutes for the cue sheet. Use an HTTPS URL or a Daydream upload key.",
            "additionalProperties": False,
            "oneOf": [{"required": ["url"]}, {"required": ["key"]}],
        },
        "duration": {"type": "number", "minimum": 2, "maximum": 120, "description": "Seconds."},
        "bpm": {**INTEGER, "minimum": 40, "maximum": 200},
        "key": {**STRING, "description": "A major or minor key, such as F# minor."},
        "loop": {"type": "boolean"},
        "seed": {**INTEGER, "minimum": 0, "maximum": 2147483647},
        "variations": {**INTEGER, "minimum": 1, "maximum": 2},
    })
    params["dependentRequired"] = {"video": ["cue"]}
    params["oneOf"] = [
        {
            "required": ["prompt"],
            "not": {"anyOf": [{"required": [name]} for name in ("picture", "image_url", "cue")]},
            "properties": {"duration": {"minimum": 10}, "bpm": {"minimum": 60}},
        },
        {"required": ["picture"], "not": {"required": ["cue"]}},
        {"required": ["image_url"], "not": {"required": ["cue"]}},
        {
            "required": ["cue"],
            "anyOf": [{"required": ["duration"]}, {"required": ["video"]}],
            "not": {"anyOf": [{"required": ["picture"]}, {"required": ["image_url"]}]},
            "properties": {"bpm": {"minimum": 60}},
        },
    ]
    spec["paths"]["/generate"] = submission(
        "Generate instrumental music",
        "Reserve daydream/music and send a text prompt, a picture with an optional prompt, "
        "or a cue sheet with a duration or video.",
        params,
        {"description": "Invalid song parameters"},
    )
    spec["paths"]["/generate"]["post"]["responses"]["503"] = {"description": "Daydream is unconfigured"}
    spec["paths"]["/events"] = events_spec()
    return spec


def tool_params(fields):
    properties = {}
    required = []
    bounds = {
        "array": ("minItems", "maxItems"),
        "integer": ("minimum", "maximum"),
        "number": ("minimum", "maximum"),
        "string": ("minLength", "maxLength"),
    }
    for name, field in fields.items():
        kind = field["type"]
        prop = {key: field[key] for key in ("type", "enum", "default", "description") if key in field}
        if field.get("format") == "url":
            prop["format"] = "uri"
        for source, target in zip(("min", "max"), bounds.get(kind, ())):
            if source in field:
                prop[target] = field[source]
        if kind == "array":
            items = field.get("items")
            if isinstance(items, dict):
                prop["items"] = tool_params(items)
            elif items == "url":
                prop["items"] = URI
        properties[name] = prop
        implicit = not field.get("optional") and "default" not in field and "min" in field
        if field.get("required", implicit):
            required.append(name)
    return object_schema(properties, *required)


def tool_request_params(tool):
    params = tool_params(tool["schema"])
    for aliases in tool["media_inputs"]:
        for name in aliases:
            params["properties"].setdefault(name, URI)
        params.setdefault("allOf", []).append({"anyOf": [
            {"required": [name], "properties": {name: {"pattern": r"\S"}}} for name in aliases
        ]})
    if tool["exactly_one"]:
        params["oneOf"] = [{"required": [name]} for name in tool["exactly_one"]]
    return params


def tools_spec(enabled, registry):
    missing = enabled.keys() - {tool["name"] for tool in registry}
    if missing:
        raise ValueError(f"Missing FFmpeg registry entries: {', '.join(sorted(missing))}")
    artifact = object_schema({
        "url": {
            "type": "string", "format": "uri-reference",
            "description": "Append this path to app_url after removing its trailing slash.",
        },
        "filename": STRING,
        "content_type": STRING,
        "size_bytes": {"type": "integer", "minimum": 0},
    }, "url", "filename", "content_type", "size_bytes")
    data = object_schema({
        "artifacts": {"type": "array", "items": artifact},
        "capability": STRING,
        "kind": {"const": "tool"},
        "elapsed_ms": INTEGER,
        "metadata": {"type": "object"},
        "units_metered": INTEGER,
        "unit_kind": STRING,
        "output_prefix": STRING,
    }, "artifacts", "capability", "kind", "elapsed_ms", "metadata", "units_metered", "unit_kind")
    error = object_schema({"error": STRING}, "error")
    spec = session_spec("Livepeer FFmpeg app", {
        "200": json_response("Tool result and session-relative artifact URLs", schema_ref("ToolResult")),
        "default": json_response("Tool execution or parameter validation failed", error),
    }, {
        "ToolResult": object_schema({"data": data}, "data"),
    })
    spec["info"]["description"] += " Each app_url accepts submissions only for the reserved tool."
    spec["paths"]["/artifacts/{id}"] = {"get": {
        "summary": "Download a session artifact",
        "description": "Fetch app_url.rstrip('/') + artifact['url'] while the session lease is active.",
        "parameters": [{
            "name": "id",
            "in": "path",
            "required": True,
            "schema": {"type": "string", "pattern": "^[a-f0-9]{32}$"},
        }],
        "responses": {
            "200": {"description": "Artifact bytes in the artifact's media type", "content": {"*/*": {}}},
            **SESSION_ERRORS,
        },
    }}
    for tool in registry:
        name = tool["name"]
        if name not in enabled:
            continue
        component = f"{name}-params"
        spec["components"]["schemas"][component] = tool_request_params(tool)
        params = schema_ref(component)
        spec["paths"][f"/{name}"] = submission(
            name,
            f"{tool['description']} Send parameters directly or in a params object. "
            "Parameter validation errors are returned by GET /result after submission.",
            {"anyOf": [
                {**params, "not": {"required": ["params"]}},
                object_schema({"params": params}, "params"),
            ]},
            json_response("Invalid JSON body", error),
        )
    return spec
