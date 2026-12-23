from fastapi import APIRouter, Security, HTTPException, Body, Path, Query, Depends, WebSocket, WebSocketDisconnect
from typing import List, Dict, Optional, Union
from pydantic import BaseModel, Field, field_validator
from enum import Enum
from common.auth import azure_scheme, scopes
from common.log import logger
from common.role_based_access import granted_roles, required_roles
from common.socket import ConnectionManager
from db.future_gadget_lab_data_service import (
    FutureGadgetLabDataService,
    ExperimentStatus,
    calculate_worldline_status,
)

from common.config import mock_mode_active, tfconfig

# Initialize router
future_gadget_api_router = APIRouter(tags=["Future Gadget Lab"])

# Initialize data service based on environment configuration
if mock_mode_active:
    # Important: import this only when mock enabled - locally, because on deploy the mock folder does not exist
    from mock.mock_future_gadget_lab_data_service import MockFutureGadgetLabDataService
    fgl_service = MockFutureGadgetLabDataService()
else:
    try:
        cosmos_endpoint_entry = tfconfig.get("cosmos_account_endpoint")
        cosmos_endpoint = cosmos_endpoint_entry.get("value") if isinstance(cosmos_endpoint_entry, dict) else None
        if not cosmos_endpoint:
            cosmos_host_entry = tfconfig.get("cosmos_account_hostname")
            host_value = cosmos_host_entry.get("value") if isinstance(cosmos_host_entry, dict) else None
            if not host_value:
                raise RuntimeError("Missing Cosmos configuration value 'cosmos_account_hostname'")
            account_name = host_value.split(".")[0]
            cosmos_endpoint = f"https://{account_name}.documents.azure.com:443/"

        cosmos_db_entry = tfconfig.get("cosmos_database_name")
        cosmos_database = cosmos_db_entry.get("value") if isinstance(cosmos_db_entry, dict) else None
        if not cosmos_database:
            raise RuntimeError("Missing Cosmos configuration value 'cosmos_database_name'")

        cosmos_container_entry = tfconfig.get("cosmos_container_name")
        cosmos_container = cosmos_container_entry.get("value") if isinstance(cosmos_container_entry, dict) else None
        if not cosmos_container:
            raise RuntimeError("Missing Cosmos configuration value 'cosmos_container_name'")

        fgl_service = FutureGadgetLabDataService(
            cosmos_account_uri=cosmos_endpoint,
            cosmos_database=cosmos_database,
            cosmos_container=cosmos_container,
        )
    except KeyError as exc:  # pragma: no cover - configuration errors surfaced at runtime
        raise RuntimeError(f"Missing Cosmos configuration value from terraform outputs: {exc}") from exc

# Create connection manager for experiments only
experiment_connection_manager = ConnectionManager(
    receiver_roles=["Admin"],
    sender_roles=["Admin"]
)

# Add a new connection manager for worldline status updates
worldline_connection_manager = ConnectionManager(
    receiver_roles=None,  # Allow any authenticated user to receive
    sender_roles=["Admin"]  # Only Admins can send
)

# --- Pydantic Models for Request/Response Validation ---

class ExperimentBase(BaseModel):
    """The client-supplied part of an experiment.

    ``creator_id`` is deliberately *not* a field here (issue #173): the
    attribution of a record is the authenticated caller's, so it is
    derived server-side from the token in ``create_experiment`` /
    ``update_experiment``. Whatever the request body contains under
    ``creator_id`` is dropped by pydantic (extra fields are ignored by
    default), so a client can no longer choose the attribution the lab
    shows in the admin table, the worldline tooltip and the worldline
    history.
    """

    name: str
    description: str 
    status: ExperimentStatus
    collaborators: List[str] = []
    results: Optional[str] = None
    world_line_change: Optional[float] = None
    timestamp: Optional[str] = None
    
    # Validator for world_line_change
    @field_validator('world_line_change', mode='before')
    def convert_to_float(cls, v):
        if isinstance(v, str) and v.strip():
            try:
                return float(v)
            except ValueError:
                raise ValueError(f"Could not convert {v} to float")
        return v

class ExperimentCreate(ExperimentBase):
    pass

class ExperimentUpdate(BaseModel):
    """The client-supplied part of an experiment update.

    No ``creator_id`` here either - see :class:`ExperimentBase` and
    issue #173. The handler writes the authenticated caller's identity
    into the stored record, so an update cannot make the record claim an
    attribution the client picked.
    """

    name: Optional[str] = None
    description: Optional[str] = None
    status: Optional[ExperimentStatus] = None
    collaborators: Optional[List[str]] = None
    results: Optional[str] = None
    world_line_change: Optional[float] = None
    timestamp: Optional[str] = None
    
    # Validator for world_line_change
    @field_validator('world_line_change', mode='before')
    def convert_to_float(cls, v):
        if v is None:
            return v
        if isinstance(v, str) and v.strip():
            try:
                return float(v)
            except ValueError:
                raise ValueError(f"Could not convert {v} to float")
        return v

# --- API Routes ---

# ----- EXPERIMENTS ROUTES ONLY -----

@future_gadget_api_router.get("/lab-experiments", response_model=List[Dict])
@required_roles(["Admin"])
async def get_all_experiments(
    name: Optional[str] = Query(None, description="Filter by experiment name"),
    status: Optional[ExperimentStatus] = Query(None, description="Filter by experiment status"),
    token=Security(azure_scheme, scopes=scopes)
):
    logger.info("Future Gadget Lab API - Getting all experiments")
    if name or status:
        query_params = {}
        if name:
            query_params["name"] = name
        if status:
            query_params["status"] = status
        return fgl_service.search_experiments(query_params)
    return fgl_service.get_all_experiments()

@future_gadget_api_router.get("/lab-experiments/{experiment_id}", response_model=Dict)
@required_roles(["Admin"])
async def get_experiment_by_id(
    experiment_id: str = Path(..., description="The ID of the experiment to retrieve"),
    token=Security(azure_scheme, scopes=scopes)
):
    logger.info(f"Future Gadget Lab API - Getting experiment with ID: {experiment_id}")
    experiment = fgl_service.get_experiment_by_id(experiment_id)
    if not experiment:
        raise HTTPException(status_code=404, detail=f"Experiment with ID {experiment_id} not found")
    return experiment

@future_gadget_api_router.post("/lab-experiments", response_model=Dict, status_code=201)
@required_roles(["Admin"])
async def create_experiment(
    experiment: ExperimentCreate,
    token=Security(azure_scheme, scopes=scopes)
):
    logger.info(f"Future Gadget Lab API - Creating new experiment: {experiment.name}")
    
    # Get username directly from token
    username = getattr(token, "preferred_username", "unknown")

    # The attribution is the authenticated caller's, never the client's
    # word for it (issue #173). `creator_id` is not part of the request
    # model, so the body cannot contribute one - the server writes the
    # token identity into the stored record.
    experiment_payload = {**experiment.model_dump(), "creator_id": username}

    # Create the experiment in database
    created_experiment = fgl_service.create_experiment(experiment_payload)
    
    # Broadcast to experiment subscribers using server broadcast
    await experiment_connection_manager.broadcast_server(
        data={
            **created_experiment,
            "actor": username,  # Add this line
            "type": "create"
        },
        type="create",
        username=f"Lab Member: {username}"
    )
    
    # Broadcast worldline status update to all users
    await broadcast_worldline_status(
        experiment=created_experiment,
        username=f"Lab Member: {username}",
        custom_message=f"New experiment '{created_experiment['name']}' created"
    )
    
    return created_experiment

@future_gadget_api_router.put("/lab-experiments/{experiment_id}", response_model=Dict)
@required_roles(["Admin"])
async def update_experiment(
    experiment_id: str = Path(..., description="The ID of the experiment to update"),
    experiment: ExperimentUpdate = Body(...),
    token=Security(azure_scheme, scopes=scopes)
):
    logger.info(f"Future Gadget Lab API - Updating experiment with ID: {experiment_id}")
    existing_experiment = fgl_service.get_experiment_by_id(experiment_id)
    if not existing_experiment:
        raise HTTPException(status_code=404, detail=f"Experiment with ID {experiment_id} not found")
    
    # Get username directly from token
    username = getattr(token, "preferred_username", "unknown")

    # Same rule as on create (issue #173): the client cannot name the
    # attribution, the server derives it from the token - so the record
    # is attributed to the account that wrote it.
    experiment_payload = {
        **experiment.model_dump(exclude_unset=True),
        "creator_id": username,
    }

    updated_experiment = fgl_service.update_experiment(experiment_id, experiment_payload)
    
    # Broadcast to experiment subscribers using server broadcast
    await experiment_connection_manager.broadcast_server(
        data={
            **updated_experiment,
            "actor": username,  # Add this line
            "type": "update"
        },
        type="update",
        username=f"Lab Member: {username}"
    )
    
    # Broadcast worldline status update to all users
    await broadcast_worldline_status(
        experiment=updated_experiment,
        username=f"Lab Member: {username}",
        custom_message=f"Experiment '{updated_experiment['name']}' updated"
    )
    
    return updated_experiment

@future_gadget_api_router.delete("/lab-experiments/{experiment_id}", response_model=Dict)
@required_roles(["Admin"])
async def delete_experiment(
    experiment_id: str = Path(..., description="The ID of the experiment to delete"),
    token=Security(azure_scheme, scopes=scopes)
):
    logger.info(f"Future Gadget Lab API - Deleting experiment with ID: {experiment_id}")
    
    experiment = fgl_service.get_experiment_by_id(experiment_id)
    if not experiment:
        raise HTTPException(status_code=404, detail=f"Experiment with ID {experiment_id} not found")
    
    # Get username directly from token
    username = getattr(token, "preferred_username", "unknown")
    
    success = fgl_service.delete_experiment(experiment_id)
    if not success:
        raise HTTPException(status_code=500, detail=f"Failed to delete experiment with ID {experiment_id}")
    
    # Broadcast to experiment subscribers using server broadcast
    await experiment_connection_manager.broadcast_server(
        data={
            "id": experiment_id, 
            "name": experiment.get("name", "Unknown"),
            "actor": username,  # Add this line
            "type": "delete"
        },
        type="delete",
        username=f"Lab Member: {username}"
    )
    
    # Broadcast worldline status update to all users
    await broadcast_worldline_status(
        username=f"Lab Member: {username}",
        custom_message=f"Experiment '{experiment['name']}' deleted"
    )
    
    return {"message": f"Experiment with ID {experiment_id} successfully deleted"}

# WebSocket endpoint for experiments only
@future_gadget_api_router.websocket("/ws/lab-experiments")
async def experiment_websocket_endpoint(websocket: WebSocket):
    """WebSocket endpoint for experiment data updates"""
    try:
        await experiment_connection_manager.auth_connect(websocket)
        
        try:
            while True:
                data = await websocket.receive_text()
                await experiment_connection_manager.send_personal_message(f"Experiment channel: {data}", websocket)
        except WebSocketDisconnect:
            experiment_connection_manager.disconnect(websocket)
            logger.info(f"Client disconnected from experiment WebSocket: {websocket.state.user.get('name', 'Unknown')}")
    except Exception as e:
        logger.error(f"Experiment WebSocket error: {str(e)}")
        if websocket in experiment_connection_manager.active_connections:
            experiment_connection_manager.disconnect(websocket)

# New WebSocket endpoint for worldline status
@future_gadget_api_router.websocket("/ws/worldline-status")
async def worldline_status_websocket_endpoint(websocket: WebSocket):
    """WebSocket endpoint for worldline status updates. 
    Any authenticated user can receive updates, but only Admins can send them."""
    try:
        await worldline_connection_manager.auth_connect(websocket)
        
        try:
            while True:
                # Wait for messages (mostly for ping/pong to keep connection alive)
                data = await websocket.receive_text()
                # Only respond with current worldline status to non-admin users
                # (they can't send actual updates).
                #
                # `websocket.state.user` is the dict that
                # `ConnectionManager.auth_connect` stores (see
                # common/socket.py), so the roles have to be read with the
                # dict accessor. `getattr(..., "roles", [])` silently
                # returned the default `[]` for a dict and therefore made
                # this branch unconditional (issue #163).
                if "Admin" not in websocket.state.user.get("roles", []):
                    # Get current worldline status
                    experiments = fgl_service.get_all_experiments()
                    readings = fgl_service.get_all_divergence_readings()
                    status = calculate_worldline_status(experiments, readings)
                    
                    # Add current timestamp
                    import datetime
                    now = datetime.datetime.now(datetime.timezone.utc)
                    status["timestamp"] = now.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'
                    
                    # Send current status as response
                    await worldline_connection_manager.send_personal_message(status, websocket)
        except WebSocketDisconnect:
            worldline_connection_manager.disconnect(websocket)
            logger.info(f"Client disconnected from worldline WebSocket: {websocket.state.user.get('name', 'Unknown')}")
    except Exception as e:
        logger.error(f"Worldline WebSocket error: {str(e)}")
        if websocket in worldline_connection_manager.active_connections:
            worldline_connection_manager.disconnect(websocket)

# Add a new function to broadcast worldline status to all connected clients
async def broadcast_worldline_status(experiment: Dict = None, username: str = "Divergence Meter", custom_message: str = None):
    """
    Broadcast current worldline status to all connected clients using server broadcast.
    
    Args:
        experiment: Optional experiment to include in the calculation
                  (useful for previewing impact before saving)
        username: Optional custom username for the broadcast (defaults to "Divergence Meter")
        custom_message: Optional message to include with the broadcast
    
    This function can be called whenever the worldline status changes.
    """
    # Get all experiments from the database
    experiments = fgl_service.get_all_experiments()
    
    # If an additional experiment is provided, include it in the calculation
    if experiment is not None and experiment.get("world_line_change") is not None:
        # Create a copy of experiments to avoid modifying the original list
        calculation_experiments = experiments.copy()
        # Add the provided experiment to the temporary calculation list
        calculation_experiments.append(experiment)
    else:
        calculation_experiments = experiments
    
    # Get all divergence readings
    readings = fgl_service.get_all_divergence_readings()
    
    # Calculate worldline status with the combined experiment list
    status = calculate_worldline_status(calculation_experiments, readings)
    
    # Add current timestamp
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc)
    status["timestamp"] = now.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'
    
    # If preview experiment was included, add a flag to indicate this
    if experiment is not None:
        status["includes_preview"] = True
        status["preview_experiment"] = {
            "name": experiment.get("name", "Unnamed experiment"),
            "world_line_change": experiment.get("world_line_change", 0.0)
        }
    
    # Add a message type field to help clients distinguish the message type
    status["message_type"] = "worldline_update"
    
    # If a custom message was provided, include it in the broadcast
    if custom_message:
        status["message"] = custom_message
    
    # Use the new broadcast_server method instead of broadcast
    await worldline_connection_manager.broadcast_server(
        data=status,
        type="worldline_update",
        username=username
    )
    
    # Return the status (useful when calling this function directly)
    return status

@future_gadget_api_router.get("/worldline-status", response_model=Dict)
async def get_current_worldline_status(
    token=Security(azure_scheme, scopes=scopes)
):
    """
    Calculate the current worldline status by summing all experiment divergences.
    Returns the calculated worldline value and the closest known reading.
    """
    logger.info("Future Gadget Lab API - Getting current worldline status")
    
    # Get all experiments
    experiments = fgl_service.get_all_experiments()
    
    # Get all divergence readings
    readings = fgl_service.get_all_divergence_readings()
    
    # Calculate worldline status
    response = calculate_worldline_status(experiments, readings)
    
    # Add current timestamp in JavaScript ISO format: YYYY-MM-DDTHH:mm:ss.sssZ
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc)
    response["timestamp"] = now.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'
    
    return response

@future_gadget_api_router.get("/worldline-history", response_model=List[Dict])
async def get_worldline_history(
    token=Security(azure_scheme, scopes=scopes)
):
    """
    Calculate worldline states after each experiment.
    Returns an array of worldline states showing how the worldline changed over time.

    Issue #165: the *aggregate* worldline numbers are readable by every
    authenticated user (the Dashboard draws them), but the per-experiment
    body - name, description, status, creator, collaborators, results - is
    the very same data the `/lab-experiments` routes gate behind the
    `Admin` role. Handing it out here without the same role check was a
    read bypass: any signed-in `ReadOnly` tenant user could read the
    complete experiment corpus through this endpoint.

    So the experiment body is only attached for callers holding the
    `Admin` role - the same role policy, for the same data, as
    `/lab-experiments`. Everyone else gets the aggregate history with
    `added_experiment` left empty, which is what the Dashboard renders
    for a non-admin anyway.
    """
    logger.info("Future Gadget Lab API - Getting worldline history")

    # The experiment records are admin-only; the aggregate numbers are not.
    include_experiment_details = "admin" in granted_roles(token)

    # Get all experiments
    all_experiments = fgl_service.get_all_experiments()
    
    # Get all divergence readings
    readings = fgl_service.get_all_divergence_readings()
    
    # Sort experiments by timestamp
    sorted_experiments = sorted(
        [exp for exp in all_experiments if exp.get('timestamp')],
        key=lambda x: x.get('timestamp', ''),
    )
    
    # Calculate worldline states progressively
    history = []
    accumulated_experiments = []
    
    # Add base worldline (1.0) as starting point with no experiments
    base_state = calculate_worldline_status([], readings)
    base_state["added_experiment"] = None
    history.append(base_state)
    
    # Calculate worldline after each experiment
    for experiment in sorted_experiments:
        accumulated_experiments.append(experiment)
        
        # Calculate new state with all experiments up to this point
        state = calculate_worldline_status(accumulated_experiments.copy(), readings)
        
        # Add experiment details to the state. The body is admin-only
        # (issue #165): for every other caller the state carries the
        # aggregate numbers only, exactly like the base state above.
        if include_experiment_details:
            state["added_experiment"] = {
                "id": experiment.get("id"),
                "name": experiment.get("name"),
                "description": experiment.get("description", ""),
                "status": experiment.get("status"),
                "world_line_change": experiment.get("world_line_change", 0),
                "creator_id": experiment.get("creator_id", "Unknown"),
                "collaborators": experiment.get("collaborators", []),
                "results": experiment.get("results", ""),
                "timestamp": experiment.get("timestamp")
            }
        else:
            state["added_experiment"] = None
        
        history.append(state)
    
    # Add current timestamp to each state for consistency
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc)
    iso_now = now.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'
    for state in history:
        if "timestamp" not in state:
            state["timestamp"] = iso_now
    
    return history

@future_gadget_api_router.get("/divergence-readings", response_model=List[Dict])
async def get_divergence_readings(
    status: Optional[str] = Query(None, description="Filter by worldline status"),
    recorded_by: Optional[str] = Query(None, description="Filter by who recorded the reading"),
    min_value: Optional[float] = Query(None, description="Filter by minimum reading value"),
    max_value: Optional[float] = Query(None, description="Filter by maximum reading value"),
    token=Security(azure_scheme, scopes=scopes)
):
    """
    Get all divergence meter readings.
    This endpoint is accessible to all authenticated users.
    """
    logger.info("Future Gadget Lab API - Getting all divergence readings")
    readings = fgl_service.get_all_divergence_readings()
    
    # Apply filters if specified
    filtered_readings = readings
    if status:
        filtered_readings = [r for r in filtered_readings if r.get('status') == status]
    if recorded_by:
        filtered_readings = [r for r in filtered_readings if r.get('recorded_by') == recorded_by]
    if min_value is not None:
        filtered_readings = [r for r in filtered_readings if get_reading_value(r) >= min_value]
    if max_value is not None:
        filtered_readings = [r for r in filtered_readings if get_reading_value(r) <= max_value]
    
    return filtered_readings

# Helper function to extract reading value safely
def get_reading_value(reading: Dict) -> float:
    """Extract the reading value, handling different field names and types"""
    value = reading.get("reading")
    if value is None:
        value = reading.get("value")
    
    # Convert to float if it's a string
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return 0.0
    
    return value or 0.0