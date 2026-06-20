import uuid
import datetime
import os
import asyncio
from fastapi import FastAPI, HTTPException, Depends, Request, Body, status
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from jose import jwt, JWTError
from motor.motor_asyncio import AsyncIOMotorClient
from contextlib import asynccontextmanager
from pymongo import ReturnDocument, ASCENDING
from pydantic import BaseModel, Field, model_validator

# === Config ===
SECRET_KEY = os.getenv("SAVAGEOPS_JWT_SECRET", "SAVAGEOPS_SUPER_SECRET")
ALGORITHM = "HS256"
MONGO_URI = os.getenv("SAVAGEOPS_MONGO_URI", "mongodb://localhost:27017")
DB_NAME = "savageops_db"

EVENT_COLL = "ops_events"
PROPOSAL_COLL = "savage_proposals"
AUDIT_COLL = "audit_log"
MAX_EVENTS_PER_BATCH = 25
TOKEN_EXPIRY_MINUTES = 60

USER_DB = {
    "admin": {"password": "admin123", "role": "admin"},
    "user": {"password": "user123", "role": "user"}
}
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")

def get_current_user(token: str = Depends(oauth2_scheme)):
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id, role = payload.get("sub"), payload.get("role")
        if not user_id or not role:
            raise
        return {"user_id": user_id, "role": role}
    except:
        raise HTTPException(status_code=401, detail="JWT invalid", headers={"WWW-Authenticate": "Bearer"})

def admin_required(current_user=Depends(get_current_user)):
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin only.")
    return current_user

class OpsEvent(BaseModel):
    event_id: str = Field(default_factory=lambda: str(uuid.uuid4()), max_length=36)
    ts: str = Field(..., max_length=30)
    agent: str = Field(..., max_length=32)
    input: dict
    outcome: dict

class OpsBatch(BaseModel):
    events: list[OpsEvent]
    @model_validator(mode="before")
    @classmethod
    def check_batch_size(cls, values):
        events_obj = []
        if isinstance(values, dict):
            events_obj = values.get("events", [])
        elif isinstance(values, list):
            events_obj = values
        else:
            raise TypeError("Invalid payload shape for batch")
        if not isinstance(events_obj, list):
            raise TypeError("Events batch must be a list")
        if len(events_obj) > MAX_EVENTS_PER_BATCH:
            raise ValueError(f"Max {MAX_EVENTS_PER_BATCH} events per batch allowed.")
        return values

# === Modular SavageOps Agents ===
def run_cost_agent(event_input):
    return {"decision": "approve", "saving_found": 1200, "reason": "Idle VMs", "emoji": "💸"}

def run_compliance_agent(event_input):
    return {"decision": "approve", "issue": False, "reason": "All checks passed", "emoji": "✅"}

def run_productivity_agent(event_input):
    return {"decision": "approve", "bottleneck": "site-deploy", "suggestion": "Automate tests", "emoji": "🤖"}

def run_customer_agent(event_input):
    return {"decision": "approve", "sentiment": "positive", "churn_risk": False, "emoji": "😃"}

def run_market_agent(event_input):
    return {"decision": "approve", "trend": "up", "risk": False, "emoji": "📈"}

SAVAGE_AGENT_RUNNERS = [
    ("CostAgent", run_cost_agent),
    ("ComplianceAgent", run_compliance_agent),
    ("ProductivityAgent", run_productivity_agent),
    ("CustomerAgent", run_customer_agent),
    ("MarketAgent", run_market_agent),
]

# === Async event processing ===
async def process_event(event, db):
    agent_outputs = []
    for agent_name, agent_runner in SAVAGE_AGENT_RUNNERS:
        result = agent_runner(event.input)
        agent_outputs.append({
            "agent": agent_name,
            "input": event.input,
            "outcome": result,
            "ts": datetime.datetime.now(datetime.timezone.utc).isoformat()
        })
        if result.get("decision") == "rollback":
            await db[AUDIT_COLL].insert_one({
                "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "event": event.model_dump(),
                "agent": agent_name,
                "outcome": result,
                "rollback_triggered": True
            })
            return {"status": "rolled_back", "agent": agent_name, "reason": result.get("reason")}
    audit_doc = {
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "event_id": event.event_id,
        "agent_outputs": agent_outputs
    }
    await db[AUDIT_COLL].insert_one(audit_doc)
    return {"status": "committed", "event": audit_doc}

@asynccontextmanager
async def lifespan(app: FastAPI):
    mongo = AsyncIOMotorClient(MONGO_URI)
    db = mongo[DB_NAME]
    await db[EVENT_COLL].create_index([("ts", ASCENDING)], background=True)
    await db[PROPOSAL_COLL].create_index(
        [("awaiting_admin_approval", ASCENDING), ("approved", ASCENDING), ("timestamp", ASCENDING)],
        background=True)
    await db[AUDIT_COLL].create_index([("timestamp", ASCENDING)], background=True)
    app.state.db = db
    yield
    mongo.close()

app = FastAPI(
    title="SavageOps: Multi-Agent Operations AI",
    description="Plug-and-play, modular, multi-agent ops with concurrency.",
    lifespan=lifespan
)

@app.post("/token")
async def login_for_access_token(form_data: OAuth2PasswordRequestForm = Depends()):
    user = USER_DB.get(form_data.username)
    if not user or user["password"] != form_data.password:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect username or password.")
    now = datetime.datetime.now(datetime.timezone.utc)
    expires_delta = datetime.timedelta(minutes=TOKEN_EXPIRY_MINUTES)
    claims = {"sub": form_data.username, "role": user["role"], "exp": now + expires_delta}
    token = jwt.encode(claims, SECRET_KEY, algorithm=ALGORITHM)
    return {"access_token": token, "token_type": "bearer"}

@app.post("/events")
async def run_all_agents(
    batch: OpsBatch = Body(..., embed=True),
    request: Request = None,
    user=Depends(get_current_user)
):
    db = request.app.state.db
    results = await asyncio.gather(*[process_event(event, db) for event in batch.events])
    return {"results": results}

@app.get("/proposals")
async def get_proposals(req: Request = None, user=Depends(admin_required)):
    db = req.app.state.db
    proposals = [doc async for doc in db[PROPOSAL_COLL].find({"awaiting_admin_approval": True})]
    return JSONResponse(content=jsonable_encoder(proposals))

@app.post("/approve/{proposal_id}")
async def approve_proposal(proposal_id: str, req: Request = None, user=Depends(admin_required)):
    db = req.app.state.db
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    updated_doc = await db[PROPOSAL_COLL].find_one_and_update(
        {
            "_id": proposal_id,
            "awaiting_admin_approval": True,
            "approved": False
        },
        {
            "$set": {
                "approved": True,
                "approved_by": user["user_id"] if user else "auto_dev",
                "approved_at": now,
                "awaiting_admin_approval": False
            }
        },
        return_document=ReturnDocument.AFTER
    )
    if updated_doc:
        return {"message": "Proposal approved.", "proposal": jsonable_encoder(updated_doc)}
    return JSONResponse(status_code=404, content={"error": "Proposal not found or already approved."})

@app.get("/audit")
async def audit_log(req: Request = None, user=Depends(admin_required)):
    db = req.app.state.db
    logs = [doc async for doc in db[AUDIT_COLL].find({})]
    return JSONResponse(content=jsonable_encoder(logs))

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
