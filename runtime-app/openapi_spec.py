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


def session_servers():
    return [{
        "url": "{app_url}",
        "variables": {"app_url": {
            "default": "https://node.example/apps/runner-id/session/session-id/app",
            "description": "The app_url from the reservation response, without a trailing slash.",
        }},
    }]


def add_job_contract(spec):
    spec["components"]["securitySchemes"] = {"AppJobId": {
        "type": "apiKey", "in": "header", "name": "App-Job-Id",
        "description": (
            "Client-generated key for one logical job in this app. Encode 32 random bytes as lowercase hex "
            "and reuse the key on app requests for that job. Node forwards this header unchanged. "
            "Node session IDs and bindings belong to the separate reservation protocol."
        ),
    }}
    spec["security"] = [{"AppJobId": []}]
    spec["paths"]["/job/stop"] = {"post": {
        "summary": "Stop this app job",
        "description": "When app completion is enabled, Node also releases the reservation.",
        "responses": {
            "204": {"description": "Job stopped"},
            "400": {"description": "Missing or invalid App-Job-Id"},
            **SESSION_ERRORS,
        },
    }}
    return spec


def session_spec(title, results, schemas):
    status_responses = {
        "200": json_response("Current job state", schema_ref("SessionStatus")),
        **SESSION_ERRORS,
    }
    return add_job_contract({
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
        "servers": session_servers(),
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
                "session_id": {**STRING, "description": "App-generated diagnostic ID for this job."},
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
    })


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
        "See x-livepeer-offerings for model IDs and provider input documentation.",
        object_schema({
            "model_id": {"type": "string", "pattern": r"\S"},
            "source_url": URI,
        }, "model_id"),
        {"description": "Invalid JSON, missing model_id, or model_id does not match the reserved offering"},
    )
    spec["paths"]["/generate"]["post"]["responses"]["413"] = {
        "description": "The request costs more than the reserved offering pays, or its cost could not be determined.",
    }
    spec["paths"]["/events"] = events_spec()
    offerings = {}
    for name, model in models.items():
        if model.get("shared"):
            # A shared price-step app (LPA-819 d2): any listed model at one price; the payload names it.
            offerings[name] = {"shared": True, "model_from": "capability"}
            continue
        offering = {
            "model_id": model["model_id"],
            "input_docs": f"https://fal.ai/models/{quote(model['model_id'])}/api",
        }
        offerings[name] = offering
    spec["x-livepeer-offerings"] = offerings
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
        keys = ("type", "enum", "default", "description", "pattern", "multipleOf")
        prop = {key: field[key] for key in keys if key in field}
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
    if tool.get("allOf"):
        params["allOf"] = list(tool["allOf"])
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
