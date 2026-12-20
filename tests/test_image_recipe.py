"""Check the public image recipe boundary without cloud credentials."""

import hashlib
import io
import os
import tarfile
import unittest
from unittest.mock import Mock, patch

from vp import image_recipe as recipe
from vp import project
from tests.test_images import BASE, FILES


class Recipe(unittest.TestCase):
    def setUp(self):
        recipe.fetch.cache_clear()
        self.addCleanup(recipe.fetch.cache_clear)
        self.enterContext(patch.dict(os.environ, VP_IMAGE_RECIPE=recipe.DEFAULT))

    def test_private_payload_and_recipe_identity(self):
        for tunnel in (False, True):
            _, _, files = project.image_spec(
                Mock(call=Mock(return_value=BASE)), "demo", FILES, with_tunnel=tunnel
            )
            data, command = project.bootstrap(files)
            with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                self.assertEqual(set(archive.getnames()), {*FILES, "image_recipe.py"})
            self.assertIn(recipe.DEFAULT, command)
            self.assertEqual("check_tunnel.sh" in command, tunnel)
            files["build_image.sh"] += b"changed"
            with self.assertRaisesRegex(ValueError, "changed"):
                project.bootstrap(files)

    def test_new_pin_selects_new_image(self):
        cloud = Mock(call=Mock(return_value=BASE))
        old, _, _ = project.image_spec(cloud, "demo", FILES)
        _, inputs = project.recipe_inputs()
        inputs["build_image.sh"] += b"# release two\\n"
        data = project.payload(inputs)
        pin = hashlib.sha256(data).hexdigest()
        with (
            patch.dict(os.environ, VP_IMAGE_RECIPE=pin),
            patch("urllib.request.urlopen", return_value=io.BytesIO(data)) as fetch,
        ):
            new, _, files = project.image_spec(cloud, "demo", FILES)
            self.assertNotEqual(old, new)
            self.assertIn(pin, project.bootstrap(files)[1])
            fetch.assert_called_once()

    def test_reject_bad_pin_corruption_and_unsafe_paths(self):
        with patch("urllib.request.urlopen") as fetch:
            with self.assertRaises(ValueError):
                recipe.fetch("../bad")
            fetch.assert_not_called()
            fetch.return_value = io.BytesIO(b"wrong")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                recipe.fetch(recipe.DEFAULT)
            data = project.payload({"../bad": b"x"})
            fetch.return_value = io.BytesIO(data)
            with self.assertRaisesRegex(ValueError, "member"):
                recipe.fetch(hashlib.sha256(data).hexdigest())
