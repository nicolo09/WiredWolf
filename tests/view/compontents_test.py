import unittest
import pygame

from wiredwolf.view.components import Text, HContainer, VContainer
from wiredwolf.view.view_constants import SMALL_ELEMENT_DIV

class TestComponents(unittest.TestCase):
    """Unit test for view components"""

    starting_position=(0,0)
    window_size=(100,100)
    center_position=(int(window_size[0]/2), int(window_size[1]/2))
    padding=(10, 10)

    def setUp(self) -> None:
        self.text=Text("Test", self.starting_position)
        self.display_screen = pygame.display.set_mode(self.window_size, pygame.RESIZABLE)

    def test_horizontal_container_changes_positioning(self)->None:
        """A horizontal container changes the positioning of all elements inside it"""
        self.assertEqual(self.text.text, "Test")
        self.assertEqual(self.text.position, self.starting_position)
        HContainer(SMALL_ELEMENT_DIV, [self.text], self.display_screen.size, position=self.center_position)
        self.assertNotEqual(self.text.position, self.starting_position)

    def test_vertical_container_changes_positioning(self)->None:
        """A vertical container changes the positioning of all elements inside it"""
        self.assertEqual(self.text.text, "Test")
        self.assertEqual(self.text.position, self.starting_position)
        VContainer(SMALL_ELEMENT_DIV, [self.text], self.display_screen.size, position=self.center_position)
        self.assertNotEqual(self.text.position, self.starting_position)

    def test_on_resize_change_positioning_horizontal_container(self)->None:
        """A horizontal container changes the positioning of all elements inside it when the window gets resized"""
        before=self.text.position
        container=HContainer(SMALL_ELEMENT_DIV, [self.text], self.padding, position=self.center_position)
        container.draw(self.display_screen)
        after=self.text.position
        self.assertNotEqual(before, after)

    def test_on_resize_change_positioning_vertical_container(self)->None:
        """A vertical container changes the positioning of all elements inside it when the window gets resized"""
        before=self.text.position
        container=VContainer(SMALL_ELEMENT_DIV, [self.text], self.padding, position=self.center_position)
        container.draw(self.display_screen)
        after=self.text.position
        self.assertNotEqual(before, after)


    
