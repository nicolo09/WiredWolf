import asyncio
import copy
import logging
from typing import Any

from wiredwolf.controller import commons
from wiredwolf.controller.connections.connections import (
    ClientConnectionHandler,
    ConnectionSuite,
)
from wiredwolf.controller.connections.recovery import (
    ConnectionRecoverer,
    RecoveryFailedException,
    TCPConnectionRecoverer,
    Recoverable,
)
from wiredwolf.controller.lobbies import LobbyBrowser, LobbyBrowserFactory, LobbyInfo
from wiredwolf.controller.lobbies import Lobby
from wiredwolf.controller.messages import (
    AcknowledgeMessage,
    BaseMessage,
    ChatMessage,
    ConnectionClosedMessage,
    GameStartedMessage,
    HeartbeatMessage,
    LobbyUpdatedMessage,
    NightActionMessage,
    NotAcknowledgeMessage,
    PauseGameMessage,
    PhaseAdvanceMessage,
    StartGameMessage,
    VoteBallotMessage,
    VotePlayerMessage,
)
from wiredwolf.controller.server.game_server import (
    DuplicateIdException,
    GameServer,
    GameServerFactory,
)
from wiredwolf.controller.commons import ACK_TIMEOUT_SECONDS, DEFAULT_SERVER_PORT, Peer
from wiredwolf.model.game import GameStatus, can_perform_action_on
from wiredwolf.model.game_phases import GamePhase, NightActionResult
from wiredwolf.model.player import BasicRole, Player, Status
from wiredwolf.view.custom_events import EventSender


class GameController(Recoverable):
    """Handles the game logic and player interactions. This controller is implemented by means of
    TCP connections and mDNS for lobby discovery.
    """

    _logger = logging.getLogger(__name__)

    def __init__(self, connection_suite: ConnectionSuite, event_sender: EventSender):
        self._connection_suite: ConnectionSuite = connection_suite
        self._lobby_browser: LobbyBrowser = connection_suite.lobby_browser()
        self._lobby: Lobby | None = None
        self._server: GameServer | None = None
        self._my_self: Peer
        self._client_connection_handler: ClientConnectionHandler | None = None
        self._connection_recoverer: ConnectionRecoverer | None = (
            TCPConnectionRecoverer()
        )  # TODO: This should not be passed but created on need by a factory
        self._waiting_for_ack: dict[str, tuple[asyncio.Event, Any]] = {}
        self._game_status: GameStatus | None = None
        self._backup: GameStatus | None = None
        self._event_sender: EventSender = event_sender

    @property
    def connection_suite(self) -> ConnectionSuite:
        """Gets the connection suite.

        Returns:
            ConnectionSuite: The connection suite.
        """
        return self._connection_suite

    @property
    def connection_handler(self) -> ClientConnectionHandler | None:
        """Gets the client connection handler.

        Returns:
            ClientConnectionHandler | None: The client connection handler, or None if not connected.
        """
        return self._client_connection_handler

    @property
    def my_self(self) -> Peer:
        """Gets the local player peer.

        Returns:
            Peer: The local player peer.
        """
        return self._my_self

    @property
    def lobby_browser(self) -> LobbyBrowser:
        """Gets the lobby browser.
        Returns:
            TcpMdnsLobbyBrowser: The lobby browser.
        """
        return self._lobby_browser

    @property
    def lobby(self) -> Lobby | None:
        """Gets the current lobby (this is a copy, changes are not reflected in the controller).
        Returns:
            Lobby: The current lobby.
        """
        return copy.deepcopy(self._lobby)

    @property
    def game_status(self) -> GameStatus | None:
        """Gets the current game status (this is a copy, changes are not reflected in the controller).
        Returns:
            GameStatus | None: The current game status, or None if not in a game.
        """
        return copy.deepcopy(self._game_status)
    
    @property
    def backup(self) -> GameStatus | None:
        """Gets a stable version of the game status (this is a copy, changes are not reflected in the controller).
        Returns:
            GameStatus | None: A stable version of the game status, or None if no state is available.
        """
        return copy.deepcopy(self._backup)

    def my_self_as_player(self) -> Player | None:
        """Gets the local player as a Player object if the lobby and game status are available.

        Returns:
            Player | None: The local player as a Player object, or None if the lobby or game status is not available.
        """
        return self._peer_as_player(self._my_self)

    def _peer_as_player(self, peer: Peer) -> Player | None:
        """Gets a Player object associated with the given peer if the lobby and game status are available.

        Args:
            peer (Peer): The peer to convert.

        Returns:
            Player | None: The Player object associated with the peer, or None if not found.
        """
        if self._lobby and self._game_status:
            return next(
                (
                    player
                    for player in self._game_status.players
                    if player.id == peer.uuid
                ),
                None,
            )
        return None
    
    def _player_as_peer(self, player: Player) -> Peer | None:
        """Gets a Peer object associated with the given player if the lobby is available.

        Args:
            player (Player): The player to convert.
        """
        if self._lobby:
            return next(
                peer for peer in self._lobby.peers | self._lobby.disconnected_peers if peer.uuid == player.id
            )
        return None

    def set_username(self, username: str):
        """Sets the username for the local player.

        Args:
            username (str): The username to set.
        """
        self._my_self = Peer(username)

    async def _on_disconnect(self):
        """Handles the disconnection event by attempting to recover the connection."""
        
        async def show_error_and_go_home(error: str):
            self._event_sender.error_occurred("Connection closed", error)
            await asyncio.sleep(
                commons.ERROR_PAUSE_TIME
            )  # Wait for a moment to let the user read the message
            self._event_sender.error_ended_go_to_home()

        # If there is no game in progress, do not attempt to recover the connection
        if self._game_status is None:
            self._logger.info("No game in progress. No need to recover connection.")
            await show_error_and_go_home("Connection lost. No game in progress.")
            return
        # If the game has ended, do not attempt to recover the connection
        if self._game_status.phase in [
            GamePhase.VILLAGERS_VICTORY,
            GamePhase.WEREWOLVES_VICTORY,
        ]:
            self._logger.info("Game has ended. No need to recover connection.")
            await show_error_and_go_home("Connection lost. Game has ended.")
            return

        if self._server is None:
            # This client disconnected, show the user that an error occurred
            self._event_sender.waiting_for_reconnection()

        self._logger.warning("Connection lost. Attempting to recover...")
        if self._connection_recoverer:
            try:
                (
                    self._lobby,
                    self._server,
                    self._client_connection_handler,
                ) = await self._connection_recoverer.recover(self)
                self._client_connection_handler.set_on_message(self._on_message)
                self._client_connection_handler.set_on_disconnect(self._on_disconnect)
                await self._client_connection_handler.start_receiving()
                if self._server:
                    await self._server.start_game()
            except RecoveryFailedException as e:
                self._logger.error("Failed to recover connection.")
                asyncio.create_task(show_error_and_go_home(str(e)))
        else:
            self._logger.error("No connection recoverer available.")
            asyncio.create_task(
                show_error_and_go_home("Connection lost and cannot recover it.")
            )

    async def create_lobby(self, name: str, password: str | None = None) -> Lobby:
        """Creates a new lobby and local server.

        Args:
            name (str): The name of the lobby.
            password (str | None, optional): The lobby password or None if no password is set.

        Raises:
            RuntimeError: If the lobby could not be created.

        Returns:
            Lobby: The created lobby.
        """
        self._lobby = Lobby(self._my_self, name=name, password=password)
        if self.lobby is not None:
            (
                self._server,
                self._client_connection_handler,
            ) = await GameServerFactory.get_game_server(
                self.lobby, self._connection_suite
            )
            self._client_connection_handler.set_on_message(self._on_message)
            self._client_connection_handler.set_on_disconnect(self._on_disconnect)
            await self._client_connection_handler.start_receiving()
            await self._server.start_listening()
            self._lobby_browser = LobbyBrowserFactory.get_lobby_browser(
                service_manager=self._connection_suite.service_manager()
            )
            await self._lobby_browser.publish_lobby(
                self._lobby.lobby_info(), DEFAULT_SERVER_PORT
            )
            return self.lobby
        else:
            raise RuntimeError("Failed to create lobby.")

    async def leave(self) -> None:
        """Leaves the current lobby and shuts down the server if applicable."""
        # Checks if this controller has a server to shut down
        if self._server:
            await self._server.close()
            self._server = None
        # Checks if this controller is publishing a lobby
        if self._lobby_browser.is_publishing_lobby:
            await self.stop_publishing_lobby()
        # Checks if this controller has a client connection to close
        if self._client_connection_handler:
            await self._client_connection_handler.close()
            self._client_connection_handler = None
        # Reset the lobby status
        self._lobby = None
        # Reset the game status
        self._game_status = None
        self._backup = None

    async def stop_publishing_lobby(self):
        """Stops publishing the lobby, leaving the server open but not advertising it. This is typically called when the game starts."""
        if self._lobby:
            await self._lobby_browser.stop_publishing_lobby()

    async def join_lobby(
        self, lobby_name: LobbyInfo, lobby_password: str | None
    ) -> Lobby:
        """Joins a lobby by its name.

        Args:
            lobby_name (LobbyInfo): The info of the lobby to join.
            lobby_password (str | None): The password for the lobby or None if no password is set.
        """
        while self._lobby is None or self._client_connection_handler is None:
            try:
                (
                    self._client_connection_handler,
                    self._lobby,
                ) = await self._lobby_browser.connect_to_lobby_by_id(
                    self._my_self, lobby_name.uuid, lobby_password
                )
            except DuplicateIdException as e:
                self._logger.error("Failed to join lobby: %s", e)
                new_uuid: str = (
                    e.new_id if e.new_id is not None else commons.peer_id_generator()
                )
                self._my_self = Peer(self._my_self.name, new_uuid)
                self._logger.info("Updated UUID: %s. Retrying...", new_uuid)
        self._client_connection_handler.set_on_message(self._on_message)
        self._client_connection_handler.set_on_disconnect(self._on_disconnect)
        await self._client_connection_handler.start_receiving()
        return self._lobby

    def start_listening_for_lobbies(self) -> None:
        def remove_and_readd_lobby(lobby_info: LobbyInfo):
            """Removes and re-adds a lobby to the discovered lobbies list. This is used to update the
            lobby information when it changes."""
            self._event_sender.remove_discovered_lobby(lobby_info)
            self._event_sender.new_discovered_lobby(lobby_info)

        """Starts listening for available lobbies."""
        self._lobby_browser.start_lobby_browser(
            lambda lobby_info: self._event_sender.new_discovered_lobby(lobby_info),
            lambda lobby_info: self._event_sender.remove_discovered_lobby(lobby_info),
            lambda lobby_info: remove_and_readd_lobby(lobby_info),
        )

    def stop_listening_for_lobbies(self) -> None:
        """Stops listening for available lobbies."""
        self._lobby_browser.stop_lobby_browser()

    def _on_message(self, message: BaseMessage):
        # This method is called upon receiving a message from the server
        match message:
            case AcknowledgeMessage():
                # Notify the waiting coroutine that the acknowledgment has been received
                if message.id in self._waiting_for_ack:
                    if message.result is not None:
                        self._waiting_for_ack[message.id] = (
                            self._waiting_for_ack[message.id][0],
                            message.result,
                        )
                    self._waiting_for_ack[message.id][0].set()
            case NotAcknowledgeMessage():
                # Notify the waiting coroutine that an error has occurred
                self._waiting_for_ack[message.id] = (
                    self._waiting_for_ack[message.id][0],
                    message.error,
                )
                if message.id in self._waiting_for_ack:
                    self._waiting_for_ack[message.id][0].set()
            case LobbyUpdatedMessage():
                # Update the lobby information and notify the view about any changes in the lobby's peers
                self._logger.info("Lobby information updated.")
                old_lobby = self._lobby
                self._lobby = message.lobby
                if old_lobby:
                    # If it's an update and not the first time lobby is sent, notify the view about who left or joined the lobby
                    joined_users = self._lobby.peers - old_lobby.peers
                    left_users = old_lobby.peers - self._lobby.peers
                    for user in joined_users:
                        self._event_sender.new_user_in_lobby(user)
                    for user in left_users:
                        self._event_sender.remove_user_in_lobby(user)
            case GameStartedMessage():
                # Notify the view that the game has started and update the game status
                self._logger.info("Game has started.")
                self._game_status = message.status
                self._backup = message.backup
                self._event_sender.game_started_by_master()
                myself = self.my_self_as_player()
                if myself is not None:
                    self._event_sender.user_role()
                self._event_sender.start_first_day()  # TODO: Shouldn't this be view logic?
            case PhaseAdvanceMessage():
                # Notify the view that the game phase has advanced and update the game status accordingly
                self._logger.info("Game phase has advanced, updating game status.")
                self._game_status = message.game_status
                self._backup = message.backup
                
                # Separate the deaths from the disconnections to better handle them
                disconnections: list[Player] = []
                victims: list[Player] = []
                
                if message.outcome.someone_died():
                    for player in message.outcome.deaths:
                        if player.status is Status.REMOVED:
                            disconnections.append(player)
                        elif player.status is Status.DEAD:
                            victims.append(player)
                        else:
                            self._logger.error(
                                "Player %s has an unexpected status: %s",
                                player.name,
                                player.status,
                            )
                            
                if disconnections:
                    self._logger.info("A player has died due to disconnection in this phase.")
                    for player in disconnections:
                        self._event_sender.display_chat_message(f"{player.name} has disconnected.")
                if self.my_self.uuid in [player.id for player in victims]:
                    self._event_sender.player_is_dead()
                match message.outcome.new_phase:
                    case GamePhase.DAY_DISCUSSION:
                        self._event_sender.end_night(self._game_status.day_count)
                        if victims:
                            self._logger.info("Someone died during the night.")
                            for player in victims:
                                self._event_sender.message_player_killed_during_night(
                                    player.name
                                )
                    case GamePhase.DAY_ACCUSING:
                        if self._game_status is not None:
                            if message.is_resumed:
                                self._event_sender.end_night(self._game_status.day_count)
                            votable_peers = [
                                Peer(player.name, player.id)
                                for player in self._game_status.players
                                if player.is_alive() and player.id != self._my_self.uuid
                            ]
                            self._event_sender.start_nomination_for_execution(
                                votable_peers
                            )
                        else:
                            self._logger.error("Game status is not available.")
                    case GamePhase.DAY_BALLOT:
                        accused_player = message.outcome.get_accused_player()
                        if accused_player is not None:
                            peer = self._player_as_peer(accused_player)
                            if peer is not None:
                                self._event_sender.user_to_nominated_for_ballot(peer)
                        else:
                            self._logger.error(
                                "Game status, lobby, or accused player is not available."
                            )
                    case GamePhase.BALLOT_RESULT:
                        accused_player = message.outcome.get_accused_player()
                        if accused_player is not None:
                            if message.is_resumed:
                                peer = self._player_as_peer(accused_player)
                                if peer is not None:
                                    self._event_sender.user_to_nominated_for_ballot(peer)
                            self._event_sender.end_ballot()
                            if accused_player in victims:
                                self._logger.info(
                                    "Day ballot phase ended with an execution."
                                )
                                self._event_sender.message_player_executed(accused_player.name)
                            elif accused_player in disconnections:
                                self._logger.info(
                                    "Day ballot phase ended with an execution due to disconnection."
                                )
                                self._event_sender.display_chat_message(f"{accused_player.name} was executed due to disconnection.")
                            else:
                                self._logger.info(
                                    "Day ballot phase ended with no execution."
                                )
                                self._event_sender.message_player_spared(
                                    accused_player.name
                                )
                        else:
                            self._logger.error(
                                "Accused player is not available."
                            )
                    case GamePhase.NIGHT:
                        if self._game_status is not None:
                            my_self = self.my_self_as_player()
                            if my_self is not None and self.lobby is not None:
                                self._event_sender.start_night(
                                    my_self.role is BasicRole.VILLAGER,
                                    self._game_status.day_count,
                                )
                                self._event_sender.can_use_powers_on(
                                    [
                                        peer
                                        for peer in self.lobby.peers
                                        if self._peer_as_player(peer)
                                        in can_perform_action_on(
                                            my_self, self._game_status
                                        )
                                    ]
                                )
                    case GamePhase.NIGHT_RESULT:
                        my_self = self.my_self_as_player()
                        # If the game is resumed we must restore the night screen
                        if message.is_resumed and my_self is not None and self.lobby is not None:
                            self._event_sender.start_night(
                                my_self.role is BasicRole.VILLAGER,
                                self._game_status.day_count,
                            )
                            self._event_sender.can_use_powers_on(
                                [
                                    peer
                                    for peer in self.lobby.peers
                                    if self._peer_as_player(peer)
                                    in can_perform_action_on(
                                        my_self, self._game_status
                                    )
                                ]
                            )
                        # Disabling actions in case that the player didn't perform any action in time
                        self._event_sender.end_night_actions()
                        if my_self is not None:
                            if my_self.role is BasicRole.WEREWOLF:                                
                                if victims:
                                    for player in victims:
                                        self._event_sender.display_chat_message("Werewolves successfully killed " + player.name + ".")
                                else:
                                    self._event_sender.display_chat_message("Werewolves didn't kill anyone.")
                            else:
                                for action in message.outcome.get_night_actions():
                                    if action.player.id == my_self.id:
                                        self._event_sender.display_chat_message(action.message)
                                        
                    case GamePhase.VILLAGERS_VICTORY | GamePhase.WEREWOLVES_VICTORY:
                        self._logger.info("Game has ended with a victory.")
                        if message.outcome.new_phase == GamePhase.VILLAGERS_VICTORY:
                            self._event_sender.villager_win()
                        elif message.outcome.new_phase == GamePhase.WEREWOLVES_VICTORY:
                            self._event_sender.werewolf_win()
            case ChatMessage():
                # Display the chat message
                self._logger.info(
                    "Chat message received from %s: %s", message.sender, message.message
                )
                if message.sender and message.message:
                    if message.is_info_message():
                        self._event_sender.display_chat_message(message.message)
                    else:
                        self._event_sender.display_chat_message(
                            f"{message.sender.name}: {message.message}"
                        )
                else:
                    self._logger.warning(
                        "Received chat message with missing sender or message content."
                    )
            case PauseGameMessage():
                # Pause the game
                self._logger.info("Game has been paused.")
                self._event_sender.error_occurred(
                    "Game Paused", "The game has been paused by the server."
                )
            case HeartbeatMessage():
                # Handle heartbeat messages if needed
                pass
            case _:
                self._logger.warning("Unhandled message type: %s", type(message))

    async def _wait_for_acknowledgment(self, message_id: str) -> Any:
        """Waits for an acknowledgment for a message with the given ID.

        Args:
            message_id (str): The ID of the message to wait for acknowledgment.
        """
        try:
            async with asyncio.timeout(ACK_TIMEOUT_SECONDS):
                await self._waiting_for_ack[message_id][0].wait()
            if self._waiting_for_ack[message_id][1] is not None:
                result = self._waiting_for_ack[message_id][1]
                if isinstance(result, Exception):
                    self._logger.error(
                        "Error NACK received for message: %s", message_id
                    )
                    raise result
                else:
                    self._logger.info("ACK received for message: %s", message_id)
                    return result
        except TimeoutError as e:
            self._logger.warning("ACK timeout for message: %s", message_id)
            raise e
        finally:
            del self._waiting_for_ack[message_id]

    async def _send_message_and_wait_for_ack(self, message: BaseMessage) -> Any:
        """Sends a message and waits for an acknowledgment.

        Args:
            message (BaseMessage): The message to send.
        Raises:
            RuntimeError: If not connected to a lobby.
        Returns:
            Any: The result of the acknowledgment, if any.
        """
        if self._client_connection_handler is None:
            raise RuntimeError("Not connected to a lobby.")
        self._waiting_for_ack[message.id] = (asyncio.Event(), None)
        await self._client_connection_handler.send_obj(message)
        return await self._wait_for_acknowledgment(message.id)

    async def send_chat_message(self, message: str, is_info: bool = False):
        """Sends a chat message to all peers in the lobby.

        Args:
            message (str): The chat message to send.
            is_info (bool): Whether the message is contains information or is a regular chat message.
        """
        if self._client_connection_handler is None:
            raise RuntimeError("Not connected to a lobby.")
        await self._client_connection_handler.send_obj(
            ChatMessage(
                self._my_self,
                message,
                self._game_status.phase if self._game_status else None,
                is_info=is_info
            )
        )

    async def start_game(self):
        """Sends a request to start the game. This method may be called only by the lobby owner."""
        try:
            await self._send_message_and_wait_for_ack(StartGameMessage(self._my_self))
            await self.stop_publishing_lobby()
        except Exception as e:
            self._logger.error("Failed to start game: %s", e)
            raise

    async def choose_player(self, player: Peer):
        """Chooses a player in the lobby. This method may be called only during a voting phase or during the night phase if the player can do an action.

        Args:
            player (Peer): The player to choose.
        """
        if self._game_status:
            if self._game_status.phase is GamePhase.NIGHT:
                await self._send_message_and_wait_for_ack(
                    NightActionMessage(self._my_self, player.uuid)
                )
                my_self = self.my_self_as_player()
                if my_self != None: 
                    if my_self.role is BasicRole.WEREWOLF:
                        #Message for werewolves
                        #This is sent to all other werewolves
                        await self.send_chat_message(f"Werewolf {my_self.name} has voted for {player.name}.", is_info=True)

                    else:
                        #Message for all non-werewolves
                        self._event_sender.display_chat_message(
                            f"You have chosen {player.name}."
                        )        
                        
            else:
                await self._send_message_and_wait_for_ack(
                    VotePlayerMessage(self._my_self, player.uuid)
                )
                await self.send_chat_message(f"{self.my_self.name} has voted for {player.name}.", is_info=True)

    async def vote_guilty(self):
        """Votes for the selected player to be guilty. This method may be called only during a
        guilty decision voting phase."""
        # TODO: Change this and vote_innocent to a single method that takes a boolean parameter, since the logic is the same for both
        await self._send_message_and_wait_for_ack(
            VoteBallotMessage(self._my_self, True)
        )

    async def vote_innocent(self):
        """Votes for the selected player to be innocent. This method may be called only during a
        guilty decision voting phase."""
        # TODO: Change this and vote_guilty to a single method that takes a boolean parameter, since the logic is the same for both
        await self._send_message_and_wait_for_ack(
            VoteBallotMessage(self._my_self, False)
        )
