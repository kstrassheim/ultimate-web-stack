from fastapi import WebSocket, WebSocketDisconnect, HTTPException
from jwt import InvalidTokenError
from common.auth import verify_token, mock_auth_active
from common.local_client import client_host, is_loopback_host
from typing import List, Optional
from common.log import logger
import asyncio
import datetime
import json

# Maximum time (seconds) to wait for the first message from a newly-opened
# WebSocket before closing it. Bounds the resource usage of clients that
# connect but never send credentials, so a malicious peer cannot pin a worker
# task by spamming half-open sockets. Tune per environment if legitimate
# clients need more headroom for their auth handshake.
AUTH_HANDSHAKE_TIMEOUT_SECONDS = 5.0

# WebSocket connection manager
class ConnectionManager:
    def __init__(
        self,
        receiver_roles: Optional[List[str]] = None,
        sender_roles: Optional[List[str]] = None,
        check_all: bool = False,
    ):
        """Initialize a connection manager with role-based permissions

        Args:
            receiver_roles: Roles allowed to connect and receive data
            sender_roles: Roles allowed to send data via this WebSocket
            check_all: If True, require all roles; if False, any matching role is sufficient
        """
        self.active_connections: list[WebSocket] = []
        # Normalize the default away from ``None`` so ``self.receiver_roles``
        # / ``self.sender_roles`` are always lists. The signature default is
        # ``None`` to avoid the mutable-default-argument trap (one shared
        # list object across every manager constructed without arguments);
        # mutating ``self.sender_roles`` on one instance would otherwise leak
        # into every other instance.
        self.receiver_roles = list(receiver_roles) if receiver_roles is not None else []
        self.sender_roles = list(sender_roles) if sender_roles is not None else []
        self.check_all = check_all

    # Connect without authentication
    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    # Connect authenticated - now validating receiver roles
    async def auth_connect(self, websocket: WebSocket):
        await websocket.accept()

        # The WebSocket handshake authenticates out of band (the client sends
        # a token in its first frame), so it never passes through the mock
        # auth scheme. It therefore needs the same loopback-only guard the
        # scheme applies: the mock identities are a development convenience
        # and must not be usable from a remote host (issue #162).
        if mock_auth_active:
            host = client_host(getattr(websocket, "client", None))
            if not is_loopback_host(host):
                logger.warning(
                    f"WebSocket connection attempt from non-local client {host!r} "
                    "rejected (mock authentication is loopback-only)"
                )
                await self._close_with_policy_violation(
                    websocket,
                    reason="Mock authentication is only available to local clients",
                )
                return

        registered = False
        try:
            # Wait for the authentication message, but bound the wait so a peer
            # that connects and then sends nothing cannot pin this worker task
            # (or the accepted socket) indefinitely. See issue #111.
            try:
                auth_data = await asyncio.wait_for(
                    websocket.receive_json(),
                    timeout=AUTH_HANDSHAKE_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                # Surface the peer host:port so a flood of these warnings can
                # be tied back to a specific client (e.g. for rate-limiting
                # or firewalling). Not every WebSocket implementation exposes
                # client metadata, so keep the warning path safe.
                client = getattr(websocket, "client", None)
                peer = "unknown"
                if client is not None:
                    try:
                        peer = f"{client[0]}:{client[1]}"
                    except (IndexError, KeyError, TypeError):
                        pass
                logger.warning(
                    "WebSocket authentication handshake timed out after "
                    f"{AUTH_HANDSHAKE_TIMEOUT_SECONDS}s with no message from "
                    f"peer {peer}"
                )
                await self._close_with_policy_violation(
                    websocket,
                    reason="Authentication timeout",
                )
                return
            except json.JSONDecodeError:
                # The first frame wasn't valid JSON at all. Treat it the same
                # as a missing-token payload: close with 1008 (policy
                # violation), do not register, log so a malformed-frame flood
                # is distinguishable from a missing-token flood. Without this
                # branch the JSONDecodeError escapes auth_connect and the
                # outer endpoint handler closes the socket with 1006
                # (abnormal closure), which clients may interpret as a
                # transport failure rather than an auth rejection.
                logger.warning(
                    "WebSocket connection attempt with invalid JSON in first frame"
                )
                await self._close_with_policy_violation(
                    websocket,
                    reason="Invalid authentication frame",
                )
                return

            if not isinstance(auth_data, dict) or not auth_data.get("token"):
                # `receive_json()` returns whatever the client sent parsed as
                # JSON, so a malicious or buggy peer can send a list, number,
                # string, or null for the very first frame. Treat any of those
                # the same as a missing `"token"` field: close with 1008, do
                # not register the connection, and keep the worker task free.
                if isinstance(auth_data, dict):
                    logger.warning("WebSocket connection attempt with missing token")
                else:
                    logger.warning(
                        f"WebSocket connection attempt with non-dict auth payload "
                        f"({type(auth_data).__name__})"
                    )
                await self._close_with_policy_violation(
                    websocket,
                    reason="Missing authentication token",
                )
                return

            token = auth_data.get("token")
            # Clear sensitive data from memory as soon as possible
            auth_data.clear()

            try:
                # Validate token against receiver roles to allow connection
                claims = verify_token(token, self.receiver_roles, self.check_all)

                if not claims:
                    logger.warning("WebSocket connection attempt with invalid token (no claims)")
                    await self._close_with_policy_violation(
                        websocket,
                        reason="Invalid authentication token",
                    )
                    return

            except HTTPException as e:
                if e.status_code == 403:
                    logger.warning(f"Receiver role check failed during WebSocket authentication: {e.detail}")
                    await self._close_with_policy_violation(
                        websocket,
                        reason="Insufficient permissions to receive data",
                    )
                else:
                    logger.error(f"HTTP error during WebSocket authentication: {e.detail}")
                    await self._close_with_policy_violation(
                        websocket,
                        reason=e.detail,
                    )
                return
            except InvalidTokenError as e:
                logger.error(f"JWT Error during WebSocket authentication: {str(e)}")
                await self._close_with_policy_violation(
                    websocket,
                    reason="Invalid authentication token",
                )
                return
            except Exception as e:
                logger.error(f"Unexpected error during token verification: {str(e)}")
                await self._close_with_policy_violation(
                    websocket,
                    reason="Authentication server error",
                    code=1011,
                )
                return

            # Verify required fields exist in claims
            if not claims.get("sub"):
                logger.warning("WebSocket token missing required 'sub' claim")
                await self._close_with_policy_violation(
                    websocket,
                    reason="Invalid token claims",
                )
                return

            websocket.state.user = {
                "sub": claims.get("sub"),
                "name": claims.get("name", "unknown user"),
                "roles": claims.get("roles", [])
            }

            self.active_connections.append(websocket)
            registered = True
        finally:
            # `auth_connect` historically registered only after successful
            # authentication. Keep that invariant explicit if another
            # early-return or validation exception is added here later.
            if not registered and websocket in self.active_connections:
                self.disconnect(websocket)

    @staticmethod
    async def _close_with_policy_violation(
        websocket: WebSocket,
        reason: str,
        code: int = 1008,
    ) -> None:
        """Close a handshake peer once, even if it disconnected meanwhile.

        ``asyncio.wait_for`` cancels the coroutine that is awaiting the frame,
        but it does not necessarily cancel the frame read performed by the
        WebSocket transport underneath it. A client can therefore still be
        blocked in ``receive_json()`` after the outer task has timed out. Use
        one shared close path for every rejected handshake, and let a
        transport-level close settle the receive that the timeout interrupted.
        """
        try:
            await asyncio.shield(
                websocket.close(code=code, reason=reason)
            )
        except asyncio.CancelledError:
            # Do not swallow cancellation of the handshake task; the shielded
            # close keeps running while this task unwinds.
            raise
        except Exception:
            # The peer may have closed the socket already; nothing to do.
            pass

    def disconnect(self, websocket: WebSocket):
        self.active_connections.remove(websocket)

    # Validate sender roles before allowing message sending
    def _validate_sender_roles(self, websocket: WebSocket) -> bool:
        """Validate if the websocket user has appropriate sender roles
        
        Returns:
            bool: True if user has permission to send, False otherwise
        """
        if not self.sender_roles:  # If no sender roles defined, allow all
            return True
            
        user_roles = websocket.state.user.get("roles", [])
        
        # Convert roles to lowercase for case-insensitive comparison
        normalized_user_roles = [role.lower() for role in user_roles]
        normalized_sender_roles = [role.lower() for role in self.sender_roles]
        
        # Check if user has required roles based on check_all flag
        if self.check_all:
            # Need all sender roles
            return all(role in normalized_user_roles for role in normalized_sender_roles)
        else:
            # Need any sender role
            return any(role in normalized_user_roles for role in normalized_sender_roles)

    async def send_personal_message(self, message: str, websocket: WebSocket):
        # Sender role validation not required for personal messages
        # as the user is sending to themselves
        await websocket.send_text(message)
                
    # New method to send JSON data with a username property and type
    async def send(self, data: dict, type: str, websocket: WebSocket, sender_websocket: WebSocket = None):
        """
        Sends JSON data to the given websocket connection with a CRUD operation type.
        
        Args:
            data: The data payload to send
            type: Type of operation ("create", "update", "delete") 
            websocket: The WebSocket connection to send to
            sender_websocket: The WebSocket that initiated the data send, will be checked for sender roles
        
        Automatically includes:
        - `username` property extracted from websocket.state.user
        - `type` to indicate the CRUD operation
        """
        # Validate sender permission if a sender is provided
        if sender_websocket and not self._validate_sender_roles(sender_websocket):
            logger.warning(f"Data send attempt from user without sender role: {sender_websocket.state.user.get('name')}")
            return
            
            # Validate type
        valid_types = ["message", "create", "update", "delete"]
        if type not in valid_types:
            raise ValueError(f"Invalid type parameter: '{type}'. Must be one of: {', '.join(valid_types)}")
            
        username = "unknown"
        if hasattr(websocket.state, "user"):
            username = websocket.state.user.get("name", "unknown")
        
        # Add current timestamp in ISO format
        current_time = datetime.datetime.now().isoformat()

        data_with_metadata = {
            **data, 
            "username": username,
            "type": type,
            "timestamp": current_time
        }
        
        await websocket.send_json(data_with_metadata)

    async def broadcast(self, data: dict, type: str, sender_websocket: WebSocket = None, skip_self: bool = True):
        """
        Broadcasts JSON data to all connected clients with CRUD operation type.
        
        Args:
            data: The data payload to broadcast
            type: Type of operation ("create", "update", "delete")
            sender_websocket: The WebSocket that initiated the broadcast, will be checked for sender roles
            skip_self: If True, the sender will not receive their own update
        
        Automatically includes for each recipient:
        - `username` property extracted from the recipient's websocket.state.user
        - `type` to indicate the CRUD operation
        """
        # Validate sender permission if a sender websocket is provided
        if sender_websocket and not self._validate_sender_roles(sender_websocket):
            logger.warning(f"Data broadcast attempt from user without sender role: {sender_websocket.state.user.get('name')}")
            return
        
        # Send to all connected clients (except sender if skip_self is True)
        for connection in self.active_connections:
            # Skip sender if requested
            if skip_self and connection == sender_websocket:
                continue
                
            await self.send(data, type, connection)

    async def send_server(self, data: dict, type: str, websocket: WebSocket, username: str = "SERVER"):
        """
        Sends JSON data from the server to a specific client without authentication checks.
        Used for server-initiated communications where no user sender exists.
        
        Args:
            data: The data payload to send
            type: Type of operation or message 
            websocket: The WebSocket connection to send to
            username: Optional custom username to use instead of "SERVER"
        """
        # Add server indicator and timestamp
        current_time = datetime.datetime.now().isoformat()
        
        data_with_metadata = {
            **data, 
            "username": username,
            "type": type,
            "timestamp": current_time,
            "server_initiated": True
        }
        
        await websocket.send_json(data_with_metadata)

    async def broadcast_server(self, data: dict, type: str, username: str = "SERVER"):
        """
        Broadcasts JSON data from the server to all connected clients without authentication checks.
        Used for server-initiated broadcasts like system notifications or background process updates.
        
        Args:
            data: The data payload to broadcast
            type: Type of operation or message
            username: Optional custom username to use instead of "SERVER"
        """
        # Log server broadcast for audit trail
        logger.info(f"Server broadcasting message of type '{type}' from '{username}' to {len(self.active_connections)} clients")
        
        # Send to all connected clients
        for connection in self.active_connections:
            try:
                await self.send_server(data, type, connection, username)
            except Exception as e:
                # Log error but continue with other connections
                logger.error(f"Error broadcasting to client: {str(e)}")

    def get_server_sender(self):
        """Create a pseudo-sender with admin privileges for server-initiated broadcasts"""
        from types import SimpleNamespace
        
        # Create a mock WebSocket object with admin user state
        mock_sender = SimpleNamespace()
        mock_sender.state = SimpleNamespace()
        mock_sender.state.user = SimpleNamespace()
        mock_sender.state.user.roles = ["Admin"]
        
        return mock_sender
