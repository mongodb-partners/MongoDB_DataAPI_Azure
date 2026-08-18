"""
Changelog:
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


def normalize_id_filter(filter_value):
    """
    Convert `_id` filter values to ObjectId when the caller supplies valid string values.

    This fixes the common failure mode where MongoDB stores `_id` as ObjectId,
    but the API receives `_id` as a JSON string and queries fail to match.
    """
    normalized_filter = normalize_objectid_inputs(filter_value)

    if not isinstance(normalized_filter, dict) or "_id" not in normalized_filter:
        return normalized_filter

    id_value = normalized_filter["_id"]

    if isinstance(id_value, str) and ObjectId.is_valid(id_value):
        normalized_filter["_id"] = ObjectId(id_value)
    elif isinstance(id_value, dict):
        normalized_filter["_id"] = normalize_objectid_inputs(id_value)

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


def error_response(err):
    """Return a standard JSON error response."""
    return func.HttpResponse(
        json.dumps({"error": str(err)}),
        status_code=400,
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
        client = connect_to_mongodb()
        op = req.route_params.get("operation")
        db = payload.get("database")
        coll = payload.get("collection")

        if not db or not coll:
            return error_response("Both 'database' and 'collection' are required.")

        collection = client[db][coll]

        if op == "findOne":
            filter_op = normalize_id_filter(payload.get("filter", {}))
            projection = payload.get("projection", {})
            result = {"document": collection.find_one(filter_op, projection)}

        elif op == "find":
            agg_query = []
            filter_op = normalize_id_filter(payload.get("filter", {}))

            if filter_op:
                agg_query.append({"$match": filter_op})
            if payload.get("sort"):
                agg_query.append({"$sort": payload["sort"]})
            if "skip" in payload:
                agg_query.append({"$skip": payload["skip"]})
            if "limit" in payload:
                agg_query.append({"$limit": payload["limit"]})
            if payload.get("projection"):
                agg_query.append({"$project": payload["projection"]})

            result = {"documents": list(collection.aggregate(agg_query))}

        elif op == "insertOne":
            document = payload.get("document")
            if not document:
                return error_response("Send a document to insert")

            insert_op = collection.insert_one(normalize_objectid_inputs(document))
            result = {"insertedId": insert_op.inserted_id}

        elif op == "insertMany":
            documents = payload.get("documents")
            if not documents:
                return error_response("Send documents to insert")

            insert_op = collection.insert_many(normalize_objectid_inputs(documents))
            result = {"insertedIds": insert_op.inserted_ids}

        elif op in ["updateOne", "updateMany"]:
            filter_op = normalize_id_filter(payload.get("filter", {}))
            update_op_payload = normalize_objectid_inputs(payload.get("update", {}))
            upsert = payload.get("upsert", False)

            if not update_op_payload:
                return error_response("Send an update document")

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
                return error_response("Send a pipeline")

            result = {"documents": list(collection.aggregate(normalize_objectid_inputs(pipeline)))}

        else:
            return error_response("Not a valid operation")

        return success_response(result)

    except Exception as exc:
        logging.error(traceback.format_exc())
        return error_response(exc)

    finally:
        if client:
            client.close()


