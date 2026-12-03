import unittest

from wiredwolf.view.view import *

class TestView(unittest.TestCase):
    """Unit test for view custom events"""
    def setUp(self) -> None:
        pygame.init()
        width=100
        height=100
        self.display_screen = pygame.display.set_mode((width, height), pygame.RESIZABLE)
        self.gui_manager=pygame_gui.UIManager((width, height))
        self.global_state=GlobalState()
        self.panel_handler=PanelHandler(self.gui_manager)
        self.start_screen=Screens.HOME
        self.game_state_manager=GameStateManager(self.start_screen, self.panel_handler)

    def test_game_state_manager_state(self)->None:
        """The game state manager must change state correctly"""
        other_screen=Screens.LOBBY_WAITING
        #Game state manager starts on start screen
        self.assertEqual(self.game_state_manager.current_state, self.start_screen)
        #Changes to other screen
        self.game_state_manager.change_screen(other_screen)
        self.assertNotEqual(self.game_state_manager.current_state, self.start_screen)
        self.assertEqual(self.game_state_manager.current_state, other_screen)
        #Changes back to start screen
        self.game_state_manager.change_screen(self.start_screen)
        self.assertNotEqual(self.game_state_manager.current_state, other_screen)
        self.assertEqual(self.game_state_manager.current_state, self.start_screen)
