import os
import logging
from fastapi import FastAPI,Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from db.routes import router as orders_router 
from fastapi.responses import JSONResponse
from payment.mpesa import get_timestamp
from payment.mpesa import get_access_token
from payment.mpesa import get_password
from payment.mpesa import format_phone
from payment.mpesa import STKPushRequest
from payment.mpesa import STKQueryRequest
from payment.mpesa import BASE_URL
from db.services import create_dialogflow_order, get_order_by_id, update_order_status
import httpx


CONSUMER_KEY = os.getenv("CONSUMER_KEY")
CONSUMER_SECRET = os.getenv("CONSUMER_SECRET")
SHORTCODE = os.getenv("SHORTCODE")          # Paybill or Till number
PASSKEY = os.getenv("PASSKEY")              # Lipa Na M-Pesa Online passkey
CALLBACK_URL = os.getenv("CALLBACK_URL")    # public HTTPS URL ending in /mpesa/callback
MPESA_ENV = os.getenv("MPESA_ENV", "sandbox")
# "CustomerPayBillOnline" for Paybill, "CustomerBuyGoodsOnline" for Till
TRANSACTION_TYPE = os.getenv("TRANSACTION_TYPE", "CustomerPayBillOnline")

BASE_URL = (
    "https://api.safaricom.co.ke"
    if MPESA_ENV == "production"
    else "https://sandbox.safaricom.co.ke"
)


app = FastAPI()
app.include_router(orders_router)
logger = logging.getLogger(__name__)
dialogflow_orders: dict[str, dict] = {}

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "https://tamarind-store.vercel.app"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
async def read_root():
    return {"message": "Hello World"}


@app.post("/")
async def web_hook(req: Request):
    payload = await req.json()
    query_result = payload.get("queryResult", {})
    intent = query_result.get("intent", {}).get("displayName", "").casefold()
    parameters = extract_context_data(query_result)
    parameters.update(query_result.get("parameters", {}))
    session_path = payload.get("session", "")
    session_id = session_path.rsplit("/", 1)[-1]
    query_text = str(query_result.get("queryText", "")).strip().casefold().rstrip(".!?")
    
    #"queryText": "2 soda"

    if not session_id:
        return JSONResponse(content={
            "fulfillmentText": "I couldn't identify this conversation. Please start a new order."
        })

    if intent in {"order.new-order", "new.order", "new-order"}:
        dialogflow_orders[session_id] = {"session_id": session_id, "items": {}}
        return JSONResponse(content={"fulfillmentText": "What would you like to order?"})

    if intent in {"add.order", "order.add", "order.add-item"} or intent.endswith("add.order"):
        print(f"{parameters["number"]}")
        print(f"{query_text}")
        return JSONResponse(content=await add_order(parameters, session_id))

    if intent in {"remove.order", "order.remove", "order.remove-item"} or intent.endswith("remove.order"):
        return JSONResponse(content=await remove_order(parameters, session_id))

    if (
        intent in {"order.complete-order", "complete.order", "order.complete"}
        or "complete-order" in intent
        or query_text in {"no", "no thanks", "that's all", "thats all", "finish order"}
    ):
        cart = dialogflow_orders.get(session_id)
        if not cart or not cart["items"]:
            return JSONResponse(content={"fulfillmentText": "Your order has no items yet."})
        try:
            order_ids = create_dialogflow_order(session_id, cart["items"])
        except ValueError as error:
            return JSONResponse(content={"fulfillmentText": str(error)})
        except Exception:
            logger.exception("Failed to save Dialogflow order for session %s", session_id)
            return JSONResponse(content={
                "fulfillmentText": "I couldn't save your order right now. Please try again."
            })

        ordered_items = ", ".join(
            f"{quantity} {name}" for name, quantity in cart["items"].items()
        )
        del dialogflow_orders[session_id]
        return JSONResponse(content={
            "fulfillmentText": f"Your order for {ordered_items} has been placed. Order number(s): {', '.join(map(str, order_ids))}."
        })

    if intent == "track.order-context:response":
        order_number = parameters.get("number")
        if not order_number:
            return JSONResponse(content={
                "fulfillmentText": "Please provide an order number to track."
            })

        order = get_order_by_id(int(order_number))
        if order is None:
            return JSONResponse(content={
                "fulfillmentText": f"No order found with number {order_number}."
            })

        order_unit = order["order_id"]
        order_status = order["status"]
        order_time = order["created_at"]
        display_status = (
            "onTransit" if order_status == "pending"
            else "waiting list" if order_status == "failed"
            else order_status
        )
        reply = f"Your order number {order_unit} was placed at {order_time} and its payment status is {display_status}."
        return JSONResponse(content={"fulfillmentText": reply})

    return JSONResponse(content={
        "fulfillmentText": "Sorry, I didn't understand that. Would you like to add or remove an item?"
    })


def normalize_item_name(value) -> str:
    item_name = str(value).strip()
    aliases = {"soda": "Cold Drinks", "drink": "Cold Drinks", "drinks": "Cold Drinks"}
    return aliases.get(item_name.casefold(), item_name.title())


def get_items_and_quantities(params: dict, default_quantity: int = 1) -> list[tuple[str, int]]:
    item_name = next(
        (params.get(key) for key in ("product", "item", "food", "menu_item") if params.get(key)),
        None,
    )
    quantity_value = next(
        (params.get(key) for key in ("quantity", "number", "amount") if params.get(key) not in (None, "")),
        default_quantity,
    )

    item_names = item_name if isinstance(item_name, list) else [item_name]
    quantities = quantity_value if isinstance(quantity_value, list) else [quantity_value]
    if len(quantities) == 1 and len(item_names) > 1:
        quantities *= len(item_names)

    result = []
    for raw_name, raw_quantity in zip(item_names, quantities):
        if isinstance(raw_name, dict):
            raw_name = raw_name.get("name") or raw_name.get("value")
        if not raw_name:
            continue
        try:
            quantity = int(float(raw_quantity))
        except (TypeError, ValueError):
            continue
        result.append((normalize_item_name(raw_name), quantity))
    return result


async def add_order(params: dict, session_id: str):
    items = get_items_and_quantities(params)
    if not items or any(quantity <= 0 for _, quantity in items):
        return {"fulfillmentText": "Please tell me the item and a quantity greater than zero."}

    cart = dialogflow_orders.setdefault(session_id, {"session_id": session_id, "items": {}})
    for product, quantity in items:
        cart["items"][product] = cart["items"].get(product, 0) + quantity
    added_items = ", ".join(f"{quantity} {product}" for product, quantity in items)
    return {
        "fulfillmentText": f"Added {added_items}. Would you like anything else?",
        "session_id": session_id,
        "items": cart["items"],
    }


async def remove_order(params: dict, session_id: str):
    items = get_items_and_quantities(params)
    cart = dialogflow_orders.get(session_id)
    if not items or any(quantity <= 0 for _, quantity in items):
        return {"fulfillmentText": "Please tell me the item and quantity to remove."}
    if not cart:
        return {"fulfillmentText": "Your order has no items yet."}

    missing_items = [product for product, _ in items if product not in cart["items"]]
    if missing_items:
        return {"fulfillmentText": f"{', '.join(missing_items)} isn't in your current order."}
    for product, quantity in items:
        remaining = cart["items"][product] - quantity
        if remaining > 0:
            cart["items"][product] = remaining
        else:
            del cart["items"][product]
    removed_items = ", ".join(f"{quantity} {product}" for product, quantity in items)
    return {
        "fulfillmentText": f"Removed {removed_items}. Would you like anything else?",
        "session_id": session_id,
        "items": cart["items"],
    }


def extract_context_data(query_result: dict):
    for context in query_result.get("outputContexts", []):
        params = context.get("parameters", {})
        if params:
            return params
    return {}



#Mpesa api routes

@app.post("/stkpush")
async def stk_push(req: STKPushRequest):
    if not all([CONSUMER_KEY, CONSUMER_SECRET, SHORTCODE, PASSKEY, CALLBACK_URL]):
        raise HTTPException(status_code=503, detail="M-Pesa configuration is incomplete")

    phone = format_phone(req.phone)
    timestamp = get_timestamp()

    payload = {
        "BusinessShortCode": SHORTCODE,
        "Password": get_password(timestamp),
        "Timestamp": timestamp,
        "TransactionType": TRANSACTION_TYPE,
        "Amount": req.amount,
        "PartyA": phone,
        "PartyB": SHORTCODE,
        "PhoneNumber": phone,
        "CallBackURL": CALLBACK_URL,
        "AccountReference": req.account_reference,
        "TransactionDesc": req.description,
    }

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            token = await get_access_token(client)
            resp = await client.post(
                f"{BASE_URL}/mpesa/stkpush/v1/processrequest",
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
            )
            data = resp.json()
    except httpx.RequestError as error:
        raise HTTPException(status_code=502, detail=f"Could not reach M-Pesa: {error}") from error

    if resp.status_code != 200:
        raise HTTPException(status_code=resp.status_code, detail=data)

    checkout_request_id = data.get("CheckoutRequestID")
    if checkout_request_id:
        payment_transactions[checkout_request_id] = {
            "order_ids": req.order_ids,
            "phone": phone,
            "amount": req.amount,
            "status": "processing",
        }

    return {
        "MerchantRequestID": data.get("MerchantRequestID"),
        "CheckoutRequestID": checkout_request_id,
        "ResponseCode": data.get("ResponseCode"),
        "ResponseDescription": data.get("ResponseDescription"),
        "CustomerMessage": data.get("CustomerMessage"),
    }


@app.post("/mpesa/callback")
async def mpesa_callback(request: Request):
    body = await request.json()
    print("Callback received:", body)

    cb = body.get("Body", {}).get("stkCallback", {})
    checkout_request_id = cb.get("CheckoutRequestID")
    result_code = cb.get("ResultCode")
    transaction = payment_transactions.get(checkout_request_id, {})
    order_ids = transaction.get("order_ids", [])

    if result_code == 0:
        items = cb.get("CallbackMetadata", {}).get("Item", [])
        meta = {item["Name"]: item.get("Value") for item in items}
        payment_transactions[checkout_request_id] = {
            **transaction,
            "status": "paid",
            "receipt": meta.get("MpesaReceiptNumber"),
            "amount": meta.get("Amount"),
        }
        update_order_status(order_ids, "paid")
        print("PAYMENT SUCCESS:", {
            "checkout_request_id": checkout_request_id,
            "order_ids": order_ids,
            "amount": meta.get("Amount"),
            "receipt": meta.get("MpesaReceiptNumber"),
            "phone": meta.get("PhoneNumber"),
            "date": meta.get("TransactionDate"),
        })
    else:
        payment_transactions[checkout_request_id] = {
            **transaction,
            "status": "failed",
            "result_code": result_code,
            "result_desc": cb.get("ResultDesc"),
        }
        update_order_status(order_ids, "failed")
        print(f"PAYMENT FAILED [{result_code}]: {cb.get('ResultDesc')}")

    return {"ResultCode": 0, "ResultDesc": "Accepted"}


@app.post("/stkquery")
async def stk_query(req: STKQueryRequest):
    timestamp = get_timestamp()
    payload = {
        "BusinessShortCode": SHORTCODE,
        "Password": get_password(timestamp),
        "Timestamp": timestamp,
        "CheckoutRequestID": req.checkout_request_id,
    }

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            token = await get_access_token(client)
            resp = await client.post(
                f"{BASE_URL}/mpesa/stkpushquery/v1/query",
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
            )
            data = resp.json()
    except httpx.RequestError as error:
        raise HTTPException(status_code=502, detail=f"Could not reach M-Pesa: {error}") from error

    if resp.status_code != 200:
        raise HTTPException(status_code=resp.status_code, detail=data)

    local = payment_transactions.get(req.checkout_request_id)
    return {**data, "local_status": local["status"] if local else None}


# In-memory mapping used until callback processing is backed by a database table.
payment_transactions: dict[str, dict] = {}


