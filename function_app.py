"""
Changelog:
- 2026-08-18: Stopped auto-converting plain `_id` strings to ObjectId so string-based `_id` values remain supported.
- 2026-08-18: Replaced aggregate-based find logic with native MongoDB find(), sort(), skip(), and limit().
- 2026-08-18: Added recursive _id filter normalization for nested operators such as $or, $and, $in, and $eq.
- 2026-08-18: Split bad-request and internal-server-error responses for clearer API behavior.
- 2026-08-18: Fixed ObjectId handling so responses serialize nested MongoDB ObjectIds reliably.
- 2026-08-18: Added request-side ObjectId normalization for filters, updates, inserted documents, and pipelines.
- 2026-08-18: Corrected updateOne/deleteOne route comparisons that previously prevented single-document operations from running.
- 2026-08-18: Improved inline documentation and helper function names for maintainability.
"""



import json
import logging
import os
import traceback
from datetime import datetime

import azure.functions as func
from bson import ObjectId
from pymongo import MongoClient

app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)

# Controls whether ObjectId values are converted to strings before JSON serialization.
# This should remain enabled for HTTP responses because ObjectId is not JSON serializable.
ENABLE_OBJECTID_CONVERSION = os.getenv("ENABLE_OBJECTID_CONVERSION", "true").lower() == "true"


class MongoJSONEncoder(json.JSONEncoder):
    """JSON encoder that serializes MongoDB-specific and datetime values safely."""

    def default(self, value):
        if isinstance(value, datetime):
            return value.isoformat()
        if ENABLE_OBJECTID_CONVERSION and isinstance(value, ObjectId):
            return str(value)
        return super().default(value)


def serialize_mongo_types(value):
    """
    Recursively convert MongoDB-specific Python types into JSON-safe values.

    Why this exists:
    - MongoDB returns ObjectId instances, including nested ObjectIds inside arrays or subdocuments.
    - json.dumps() cannot serialize ObjectId directly.
    - Converting only top-level `_id` fields is not enough because ObjectIds may appear anywhere.
    """
    if isinstance(value, list):
        return [serialize_mongo_types(item) for item in value]

    if isinstance(value, dict):
        return {key: serialize_mongo_types(item) for key, item in value.items()}

    if ENABLE_OBJECTID_CONVERSION and isinstance(value, ObjectId):
        return str(value)

    return value


def normalize_objectid_inputs(value):
    """
    Recursively convert extended-JSON ObjectId payloads into bson.ObjectId.

    Supported request formats:
    - {"_id": "507f1f77bcf86cd799439011"}
    - {"_id": {"$oid": "507f1f77bcf86cd799439011"}}
    - nested structures inside filters, updates, inserted documents, and pipelines

    Plain strings are preserved unless they are used in MongoDB ObjectId-specific wrappers.
    This avoids incorrectly converting ordinary string fields that merely look like ObjectIds.
    """
    if isinstance(value, list):
        return [normalize_objectid_inputs(item) for item in value]

    if isinstance(value, dict):
        if set(value.keys()) == {"$oid"} and ObjectId.is_valid(value["$oid"]):
            return ObjectId(value["$oid"])
        return {key: normalize_objectid_inputs(item) for key, item in value.items()}

    return value


def convert_id_value_for_filter(value):
    """
    Normalize `_id` filter values without guessing whether plain strings should be ObjectId.

    Only explicit extended JSON ObjectId wrappers such as `{ "$oid": "..." }`
    are converted. Plain strings are preserved so collections that store string
    `_id` values continue to work correctly.
    """
    value = normalize_objectid_inputs(value)

    if isinstance(value, list):
        return [convert_id_value_for_filter(item) for item in value]

    if isinstance(value, dict):
        return {key: convert_id_value_for_filter(item) for key, item in value.items()}

    return value




def normalize_id_filter(filter_value):
    """
    Recursively normalize `_id` filters across nested MongoDB operators.

    This supports filters such as:
    - {"_id": "507f1f77bcf86cd799439011"}
    - {"_id": {"$in": ["507f1f77bcf86cd799439011"]}}
    - {"_id": {"$in": [{"$oid": "507f1f77bcf86cd799439011"}]}}
    - {"$or": [{"_id": "507f1f77bcf86cd799439011"}, {"status": "A"}]}

    Plain string `_id` values are preserved. Only explicit `{"$oid": "..."}`
    values are converted to ObjectId.
    """

    filter_value = normalize_objectid_inputs(filter_value)

    if isinstance(filter_value, list):
        return [normalize_id_filter(item) for item in filter_value]

    if not isinstance(filter_value, dict):
        return filter_value

    normalized_filter = {}
    for key, value in filter_value.items():
        if key == "_id":
            normalized_filter[key] = convert_id_value_for_filter(value)
        else:
            normalized_filter[key] = normalize_id_filter(value)

    return normalized_filter



def connect_to_mongodb():
    """Create and return a MongoDB client using the configured Atlas connection string."""
    conn_str = os.environ.get("MONGODBATLAS_CLUSTER_CONNECTIONSTRING")
    if not conn_str:
        raise Exception("MongoDB connection string not found in environment variables.")

    try:
        return MongoClient(conn_str)
    except Exception as exc:
        logging.error(f"Error connecting to MongoDB: {exc}")
        raise


def success_response(body):
    """Return a JSON HTTP response with MongoDB-safe serialization applied."""
    safe_body = serialize_mongo_types(body)
    return func.HttpResponse(
        json.dumps(safe_body, cls=MongoJSONEncoder),
        status_code=200,
        mimetype="application/json",
    )


def error_response(err, status_code=400):
    """Return a standard JSON error response with the supplied HTTP status code."""
    return func.HttpResponse(
        json.dumps({"error": str(err)}),
        status_code=status_code,
        mimetype="application/json",
    )





@app.route(route="mdb_dataapi/action/{operation}", methods=["POST"])
def mongodb_dataapi_replace(req: func.HttpRequest) -> func.HttpResponse:
    """
    Azure Function entry point that mimics selected MongoDB Data API operations.

    Supported operations:
    - findOne
    - find
    - insertOne
    - insertMany
    - updateOne
    - updateMany
    - deleteOne
    - deleteMany
    - aggregate
    """
    logging.info("Python HTTP trigger function processed a request.")

    client = None

    try:
        payload = req.get_json()
        if not isinstance(payload, dict):
            return error_response("Request body must be a JSON object.", status_code=400)

        client = connect_to_mongodb()
        op = req.route_params.get("operation")
        db = payload.get("database")
        coll = payload.get("collection")

        if not db or not coll:
            return error_response("Both 'database' and 'collection' are required.", status_code=400)

        collection = client[db][coll]

        if op == "findOne":
            filter_op = normalize_id_filter(payload.get("filter", {}))
            projection = payload.get("projection", {})
            result = {"document": collection.find_one(filter_op, projection)}

        elif op == "find":
            filter_op = normalize_id_filter(payload.get("filter", {}))
            projection = payload.get("projection", {})
            cursor = collection.find(filter_op, projection)

            if payload.get("sort"):
                cursor = cursor.sort(list(payload["sort"].items()))
            if "skip" in payload:
                cursor = cursor.skip(payload["skip"])
            if "limit" in payload:
                cursor = cursor.limit(payload["limit"])

            result = {"documents": list(cursor)}

        elif op == "insertOne":
            document = payload.get("document")
            if not document:
                return error_response("Send a document to insert", status_code=400)

            insert_op = collection.insert_one(normalize_objectid_inputs(document))
            result = {"insertedId": insert_op.inserted_id}

        elif op == "insertMany":
            documents = payload.get("documents")
            if not documents:
                return error_response("Send documents to insert", status_code=400)

            insert_op = collection.insert_many(normalize_objectid_inputs(documents))
            result = {"insertedIds": insert_op.inserted_ids}

        elif op in ["updateOne", "updateMany"]:
            filter_op = normalize_id_filter(payload.get("filter", {}))
            update_op_payload = normalize_objectid_inputs(payload.get("update", {}))
            upsert = payload.get("upsert", False)

            if not update_op_payload:
                return error_response("Send an update document", status_code=400)

            if op == "updateOne":
                update_op = collection.update_one(filter_op, update_op_payload, upsert=upsert)
            else:
                update_op = collection.update_many(filter_op, update_op_payload, upsert=upsert)

            result = {
                "matchedCount": update_op.matched_count,
                "modifiedCount": update_op.modified_count,
                "upsertedId": update_op.upserted_id,
            }

        elif op in ["deleteOne", "deleteMany"]:
            filter_op = normalize_id_filter(payload.get("filter", {}))

            if op == "deleteOne":
                delete_op = collection.delete_one(filter_op)
            else:
                delete_op = collection.delete_many(filter_op)

            result = {"deletedCount": delete_op.deleted_count}

        elif op == "aggregate":
            pipeline = payload.get("pipeline", [])
            if not pipeline:
                return error_response("Send a pipeline", status_code=400)

            result = {"documents": list(collection.aggregate(normalize_objectid_inputs(pipeline)))}

        else:
            return error_response("Not a valid operation", status_code=400)

        return success_response(result)

    except ValueError as exc:
        logging.warning(traceback.format_exc())
        return error_response(exc, status_code=400)

    except Exception:
        logging.error(traceback.format_exc())
        return error_response("Internal server error", status_code=500)

    finally:
        if client:
            client.close()



