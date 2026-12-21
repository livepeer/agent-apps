"""Daydream request schemas and build-time OpenAPI specs."""

PARTS = ("drums", "bass", "guitar", "keys", "other")
PLAN_FIELDS = ("prompt", "picture", "reference", "chords", "duration", "bpm", "key", "loop")
VIDEO_TYPES = ("video/mp4", "video/quicktime", "video/webm")
AUDIO_TYPES = tuple(f"audio/{kind}" for kind in (
    "wav", "x-wav", "wave", "mpeg", "mp3", "flac", "x-flac", "ogg", "mp4", "x-m4a", "aac", "webm",
))
HTTPS = {"type": "string", "format": "uri", "pattern": r"^[Hh][Tt][Tt][Pp][Ss]://"}
SEED = {"type": "integer", "minimum": 0, "maximum": 2147483647}
UPLOAD_INPUT = {"oneOf": [{
    "type": "object",
    "properties": {
        "type": {"enum": list(types)},
        "bytes": {"type": "integer", "minimum": 1, "maximum": limit * 1024 * 1024},
    },
    "required": ["type", "bytes"],
    "additionalProperties": False,
} for types, limit in ((AUDIO_TYPES, 25), (VIDEO_TYPES, 200))]}


def edit_schema():
    def obj(properties, *required):
        schema = {"type": "object", "properties": properties, "additionalProperties": False}
        if required:
            schema["required"] = list(required)
        return schema

    string = {"type": "string"}
    parts = {"enum": list(PARTS)}
    unit = {"type": "number", "minimum": 0, "maximum": 1}
    key = {**string, "description": "Audio key issued by /v1/uploads in this reservation."}
    audio_source = [HTTPS, obj({"url": HTTPS}, "url"), obj({"key": key}, "key")]
    follow = obj({"from": {"oneOf": [parts, *audio_source]}, "strength": unit}, "from")
    bar_range = {
        "type": "array", "items": {"type": "integer", "minimum": 1}, "minItems": 2, "maxItems": 2,
    }
    point = obj({"bar": {"type": "number", "minimum": 0}, "db": {"type": "number", "maximum": 0}}, "bar", "db")
    part = obj({
        "seed": SEED,
        "follow": obj({name: follow for name in ("rhythm", "melody", "dynamics")}),
        "audio": {"oneOf": audio_source},
        "transform": unit,
        "bars": bar_range,
        "dynamics": obj({"points": {"type": "array", "items": point, "minItems": 1, "maxItems": 32}}, "points"),
    })
    return obj({
        "edit_token": {**string, "description": "Grant returned with the finished source song."},
        "prompt": {**string, "minLength": 1, "maxLength": 400},
        "keep": {"type": "array", "items": parts, "uniqueItems": True},
        "seed": SEED,
        "key": string,
        "chords": {"oneOf": [{**string, "maxLength": 600}, {"type": "array", "items": string}]},
        "parts": {"type": "object", "propertyNames": parts, "additionalProperties": part},
        "out": {"type": "object", "propertyNames": parts, "additionalProperties": {
            "type": "array", "items": bar_range, "maxItems": 8,
        }},
    }, "edit_token")


# Only these builders need the OpenAPI helpers, which are absent from the runtime image.
def daydream_cue_schema():
    from openapi_spec import INTEGER, STRING, object_schema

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
            "propertyNames": {"enum": list(PARTS)},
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


def daydream_input_schema(*, livepeer=False):
    from openapi_spec import INTEGER, STRING, object_schema, schema_ref

    def media_object(field, schema=HTTPS):
        return {**object_schema({field: schema}, field), "additionalProperties": False}

    def upload_key(kind):
        return media_object("key", {**STRING, "description": f"{kind} key from this reservation's /v1/uploads."})

    link = [HTTPS, media_object("download_url")]
    params = object_schema({
        "prompt": {**STRING, "pattern": r"\S", "description": "Describe the track in 1 to 400 characters after trimming."},
        "picture": {"description": "HTTPS download URL for a JPEG, PNG, GIF, or WebP up to 5 MB.", "oneOf": link},
        "reference": {
            "description": "Reference audio up to 25 MB by HTTPS URL or audio upload key.",
            "oneOf": [*link, upload_key("Audio")],
        },
        "chords": {**STRING, "maxLength": 600},
        "cue": schema_ref("DaydreamCue"),
        "video": {
            "oneOf": [media_object("url"), upload_key("Video")],
            "description": "Optional guide video up to two minutes for the cue sheet.",
        },
        "duration": {"type": "number", "minimum": 2, "maximum": 120, "description": "Seconds."},
        "bpm": {**INTEGER, "minimum": 40, "maximum": 200},
        "key": {**STRING, "description": "A major or minor key, such as F# minor."},
        "loop": {"type": "boolean"},
        "seed": SEED,
        "variations": {**INTEGER, "const": 1, "default": 1},
        "plan_id": {**STRING, "description": "Plan ID from this reservation's /v1/plan. Add only seed or variations."},
    })
    sources = ["picture", "cue"]
    if livepeer:
        sources.append("image_url")
        params["properties"].update({
            "image_url": {"description": "Shorthand for picture.download_url.", "oneOf": link},
            "instrumental": {"const": True},
            "lyrics_prompt": {"type": ["string", "null"], "pattern": r"^(?:\s*\[?[Ii][Nn][Ss][Tt][Rr][Uu][Mm][Ee][Nn][Tt][Aa][Ll]\]?\s*)?$"},
        })
    params["additionalProperties"] = False
    params["dependentRequired"] = {"video": ["cue"]}
    params["dependentSchemas"] = {"cue": {"anyOf": [{"required": ["duration"]}, {"required": ["video"]}]}}
    ordinary = [{"required": ["prompt"], "not": {"anyOf": [{"required": [name]} for name in sources]}}]
    ordinary.extend({"required": [source]} for source in sources)
    params["if"] = {"required": ["plan_id"]}
    params["then"] = {"propertyNames": {"enum": ["plan_id", "seed", "variations"]}}
    params["else"] = {"oneOf": ordinary}
    return params


def daydream_schemas():
    from openapi_spec import INTEGER, STRING, URI, object_schema

    waveform = {"type": "array", "items": {"type": "number"}}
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
        "waveform": waveform,
        "stem_waveforms": {"type": "object", "additionalProperties": waveform},
        "sounds_waveform": waveform,
    })
    cue_result = {"type": ["object", "null"], "description": "The cue sheet as rendered by Daydream."}
    previews = {
        "parts": {"type": "array", "items": object_schema({
            "n": INTEGER, "k": INTEGER, "count": INTEGER, "seconds": {"type": "number"},
            "ready": {"type": "boolean"}, "mp3_url": URI,
        })},
        "playable": {"type": "array", "items": object_schema({
            "n": INTEGER, "duration": {"type": "number"}, "waveform": waveform, "mp3_url": URI,
        })},
    }
    return {
        "DaydreamCue": daydream_cue_schema(),
        "DaydreamInput": daydream_input_schema(),
        "DaydreamError": object_schema({
            "error": STRING, "message": STRING, "upstream_error": STRING, "upstream_status": INTEGER, "provider_status": INTEGER,
        }, "error"),
        "DaydreamSong": object_schema({
            "id": STRING,
            "status": {"enum": ["queued", "rendering", "done", "failed"]},
            "position": {"type": ["integer", "null"]},
            **previews,
            "takes": {"type": "array", "items": take},
            "inputs": {"description": "Which inputs shaped the song, when reported by Daydream."},
            "cue": cue_result,
            "video": {**object_schema({"cue": cue_result}), "type": ["object", "null"]},
            "sounds": {"type": "array", "items": object_schema({
                "sound": STRING, "seconds": {"type": "number"}, "wav_url": URI,
            })},
            "sounds_missing": {"type": "array", "items": STRING},
            "warnings": {"type": "array", "items": STRING},
            "edited": object_schema({"id": STRING, "n": INTEGER}, "id", "n"),
            "edit_token": {**STRING, "description": "Present on a finished song. Authorizes an edit for 24 hours."},
        }, "id", "status"),
    }


def add_daydream_operations(spec, submit_path):
    from openapi_spec import INTEGER, SESSION_ERRORS, STRING, URI, json_response, object_schema, schema_ref

    paths = spec["paths"]
    submit = paths[submit_path]["post"]
    inputs = spec["components"]["schemas"]["DaydreamInput"]["properties"]
    error = schema_ref("DaydreamError")
    plan = {
        **object_schema({name: inputs[name] for name in PLAN_FIELDS}),
        "additionalProperties": False,
        "anyOf": [{"required": ["prompt"]}, {"required": ["picture"]}],
    }
    plan_result = object_schema({
        "plan_id": STRING, "kind": {"enum": ["song", "sfx"]}, "description": STRING,
        "duration": {"type": "number"}, "bpm": INTEGER, "key": {"type": ["string", "null"]},
        "loop": {"type": "boolean"}, "planned": {"type": "boolean"},
    }, "plan_id")
    upload_key = object_schema({"key": STRING}, "key")
    upload_result = object_schema({
        "upload_url": URI, "expires_in": {**INTEGER, "minimum": 1}, "key": STRING,
        "audio": upload_key, "video": upload_key,
    }, "upload_url", "expires_in", "key")
    edit = {
        **submit,
        "summary": "Edit a finished song in a new reservation",
        "description": "Send the source song's edit_token. An identical resubmission replays the job in this reservation.",
        "parameters": [
            {"name": "id", "in": "path", "required": True, "schema": STRING},
            {"name": "n", "in": "path", "required": True, "schema": {**INTEGER, "enum": [1, 2]}},
        ],
        "requestBody": {"required": True, "content": {"application/json": {"schema": edit_schema()}}},
        "responses": {
            **submit["responses"],
            "400": json_response("Invalid edit parameters or an unknown upload key", error),
            "404": {"description": "Session unavailable or source song or edit token invalid"},
        },
    }
    preparation_errors = {
        "400": json_response("Invalid parameters or an unknown upload key", error),
        "409": {"description": "A submission or preparation request has already started"},
        "429": json_response("Preparation limit reached", error),
        **SESSION_ERRORS,
        "default": json_response("Daydream error", error),
    }
    for path, summary, request, result in (
        ("/v1/plan", "Preview a song plan in this reservation", plan, plan_result),
        ("/v1/uploads", "Get a signed PUT URL and a reservation-scoped media key", UPLOAD_INPUT, upload_result),
    ):
        paths[path] = {"post": {
            "summary": summary,
            "requestBody": {"required": True, "content": {"application/json": {"schema": request}}},
            "responses": {"200": json_response(summary, result), **preparation_errors},
        }}
    paths["/v1/songs/{id}/{n}/edit"] = {"post": edit}
    return spec


def daydream_spec():
    from openapi_spec import SESSION_ERRORS, STRING, add_job_contract, json_response, schema_ref, session_servers

    error = schema_ref("DaydreamError")
    responses = {
        **SESSION_ERRORS,
        "503": json_response("Daydream is unavailable or returned an unusable response", error),
        "default": json_response("Daydream error", error),
    }
    song = schema_ref("DaydreamSong")
    spec = {
        "openapi": "3.1.0",
        "info": {"title": "Daydream Music API", "version": "1.0.0", "description": (
            "Reserve daydream/music through Livepeer Node. Submit one version and use the returned song ID to poll "
            "every two seconds. Successful polls renew the lease. Download media from Daydream and release the reservation."
        )},
        "servers": session_servers(),
        "paths": {
            "/v1/songs": {"post": {
                "summary": "Make a song",
                "description": "An identical submission replays its saved response. Do not automatically resubmit after a failure.",
                "requestBody": {"required": True, "content": {"application/json": {"schema": schema_ref("DaydreamInput")}}},
                "responses": {
                    "202": json_response("Daydream song accepted", song),
                    "400": json_response("Invalid song parameters", error),
                    "409": {"description": "The session already has a submission with different parameters"},
                    **responses,
                },
            }},
            "/v1/songs/{id}": {"get": {
                "summary": "Get the song created by this reservation",
                "parameters": [{"name": "id", "in": "path", "required": True, "schema": STRING}],
                "responses": {"200": json_response("Daydream song status and available media", song), **responses},
            }},
            "/heartbeat": {"post": {
                "summary": "Renew the lease while preparing or uploading inputs",
                "responses": {"204": {"description": "Lease renewed"}, **SESSION_ERRORS},
            }},
        },
        "components": {"schemas": daydream_schemas()},
    }
    return add_daydream_operations(add_job_contract(spec), "/v1/songs")


def daydream_livepeer_spec():
    from openapi_spec import STRING, URI, events_spec, json_response, object_schema, schema_ref, session_spec, submission

    schemas = daydream_schemas()
    error = schema_ref("DaydreamError")
    schemas["DaydreamResult"] = object_schema({
        "url": URI, "metadata": object_schema({"daydream": schema_ref("DaydreamSong")}, "daydream"),
    }, "url", "metadata")
    spec = session_spec("Daydream Livepeer API", {
        "200": json_response("Primary MP3 and take metadata", schema_ref("DaydreamResult")),
        "503": json_response("Daydream generation or collection failed. Do not automatically resubmit.", error),
    }, schemas)
    previews = schemas["DaydreamSong"]["properties"]
    spec["components"]["schemas"]["SessionStatus"]["properties"]["progress"] = object_schema({
        "song_id": STRING, **{name: previews[name] for name in ("status", "position", "parts", "playable", "takes")},
    })
    spec["paths"]["/generate"] = submission(
        "Generate instrumental music",
        "Reserve daydream/livepeer and submit one Daydream version.",
        daydream_input_schema(livepeer=True),
        json_response("Invalid song parameters", error),
    )
    spec["paths"]["/generate"]["post"]["responses"]["503"] = json_response("Daydream is unconfigured", error)
    spec["paths"]["/events"] = events_spec()
    return add_daydream_operations(spec, "/generate")
