# template.py
#
# Copyright 2025 mirkobrombin <brombin94@gmail.com>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, in version 3 of the License.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
#

import contextlib
import os
import shutil
import uuid
from datetime import datetime
from pathlib import Path

from bottles.backend.globals import Paths
from bottles.backend.logger import Logger
from bottles.backend.models.config import BottleConfig
from bottles.backend.models.samples import Samples
from bottles.backend.utils import yaml
from bottles.backend.utils.manager import ManagerUtils
from bottles.backend.wine.prefix import PrefixError, PrefixLayout, wine_tree

logging = Logger()

LAYOUT_WINE = "wine"
LAYOUT_PROTON = "proton"


class TemplateManager:
    @staticmethod
    def template_tree(template_uuid: str) -> Path:
        """Return the folder that holds the Wine tree of a cached template."""
        path = Path(Paths.templates) / template_uuid
        return wine_tree(path) or path

    @staticmethod
    def template_layout(template_uuid: str) -> str | None:
        """Report the layout of a cached template, from its manifest or disk."""
        manifest_path = Path(Paths.templates) / template_uuid / "template.yml"
        if manifest_path.is_file():
            try:
                with manifest_path.open("r") as f:
                    manifest = yaml.load(f) or {}
            except (OSError, ValueError):
                manifest = {}
            layout = manifest.get("layout")
            if layout in (LAYOUT_WINE, LAYOUT_PROTON):
                return layout
        return TemplateManager.__detect_layout(template_uuid)

    @staticmethod
    def __detect_layout(template_uuid: str) -> str | None:
        path = Path(Paths.templates) / template_uuid
        if (path / "pfx").is_dir() and not (path / "pfx").is_symlink():
            return LAYOUT_PROTON
        if (path / "drive_c").is_dir() or (path / "system.reg").is_file():
            return LAYOUT_WINE
        return None

    @staticmethod
    def new(env: str, config: BottleConfig):
        env = env.lower()
        templates = TemplateManager.get_templates()

        for template in templates:
            if template["env"] == env:
                logging.info(f"Caching new template for {env}…")
                TemplateManager.delete_template(template["uuid"])

        _uuid = str(uuid.uuid4())
        logging.info(f"Creating new template: {_uuid}")
        bottle = ManagerUtils.get_bottle_path(config)
        template_config = config.copy()

        delattr(template_config, "Name")
        delattr(template_config, "Path")
        delattr(template_config, "Creation_Date")
        delattr(template_config, "Update_Date")

        ignored = ["dosdevices", "states", ".fvs", ".fvs2", "*.yml", ".*", "*.tmp"]

        _path = os.path.join(Paths.templates, _uuid)
        logging.info("Copying files …")

        # Wine keeps writing and removing transient files (e.g. registry .tmp
        # files) while the prefix is initialized. If one of them vanishes mid
        # copy, copytree aggregates the failures into a shutil.Error, so handle
        # it together with the missing source directory case.
        with contextlib.suppress(FileNotFoundError, shutil.Error):
            shutil.copytree(
                bottle, _path, symlinks=True, ignore=shutil.ignore_patterns(*ignored)
            )

        # An old ``pfx`` link that points at its own bottle would make every
        # future bottle built from this template loop.
        template_pfx = Path(_path) / "pfx"
        if template_pfx.is_symlink() and (
            template_pfx.resolve(strict=False) == Path(_path).resolve()
        ):
            template_pfx.unlink()

        template = {
            "uuid": _uuid,
            "env": env,
            "layout": TemplateManager.__detect_layout(_uuid),
            "runner": config.Runner,
            "created": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "config": template_config,
        }

        with open(os.path.join(_path, "template.yml"), "w") as f:
            yaml.dump(template, f)

        logging.info(f"New template {env} created", jn=True)

        if not TemplateManager.__validate_template(_uuid):
            logging.error("Template validation failed, will retry with next bottle.")
            shutil.rmtree(_path)

    @staticmethod
    def __validate_template(template_uuid: str):
        result = True
        template_path = os.path.join(Paths.templates, template_uuid)
        essentials = [
            "drive_c/ProgramData",
            "drive_c/windows",
        ]
        if not os.path.exists(template_path):
            logging.error(f"Template {template_uuid} not found!")
            result = False

        # The tree can be flat (Wine) or under pfx/ (Proton); check where the
        # Wine files really are instead of guessing from the manifest.
        tree = TemplateManager.template_tree(template_uuid)
        for essential in essentials:
            if not os.path.exists(os.path.join(tree, essential)):
                logging.error(
                    f"Template {template_uuid} is missing essential path: "
                    f"{essential} (looked in {tree})"
                )
                result = False

        path_size = sum(file.lstat().st_size for file in Path(template_path).rglob("*"))
        if path_size < 300000000:
            logging.error(f"Template {template_uuid} is too small!")
            result = False

        with open(os.path.join(template_path, "template.yml"), "r") as f:
            template = yaml.load(f) or {}
            if template.get("uuid") != template_uuid:
                logging.error(f"Template {template_uuid} has invalid uuid!")
                result = False

        return result

    @staticmethod
    def get_template_manifest(template: str):
        with open(os.path.join(Paths.templates, template, "template.yml"), "r") as f:
            return yaml.load(f)

    @staticmethod
    def get_templates():
        res = []
        templates = os.listdir(Paths.templates)

        for template in templates:
            if os.path.exists(os.path.join(Paths.templates, template, "template.yml")):
                _manifest = TemplateManager.get_template_manifest(template)
                if _manifest is not None and _manifest.get("uuid") == template:
                    res.append(_manifest)

        return res

    @staticmethod
    def delete_template(template_uuid: str):
        if not template_uuid:
            logging.error("Template uuid is not defined!")
            return

        if not os.path.exists(os.path.join(Paths.templates, template_uuid)):
            logging.error(f"Template {template_uuid} not found!")
            return

        logging.info(f"Deleting template: {template_uuid}")
        shutil.rmtree(os.path.join(Paths.templates, template_uuid))
        logging.info("Template deleted successfully!")

    @staticmethod
    def check_outdated(template: dict):
        env = template.get("env", "")
        if env not in Samples.environments:
            TemplateManager.delete_template(template.get("uuid"))
            return True

        _sample = Samples.environments[env]
        for p in _sample.get("Parameters", {}):
            _params = template.get("config", {}).get("Parameters", {})
            if p not in _params or _params[p] != _sample["Parameters"][p]:
                TemplateManager.delete_template(template.get("uuid"))
                return True

        for d in _sample.get("Installed_Dependencies", []):
            _deps = template.get("config", {}).get("Installed_Dependencies", [])
            if d not in _deps:
                TemplateManager.delete_template(template.get("uuid"))
                return True

        return False

    @staticmethod
    def get_env_template(env: str):
        _templates = TemplateManager.get_templates()
        for template in _templates:
            if template["env"] == env.lower():
                if TemplateManager.check_outdated(template):
                    logging.info(f"Deleting outdated template: {template['uuid']}")
                    return None
                return template
        return None

    @staticmethod
    def unpack_template(template: dict, config: BottleConfig) -> bool:
        logging.info(f"Unpacking template: {template['uuid']}")
        bottle = Path(ManagerUtils.get_bottle_path(config))
        _path = Path(Paths.templates) / template["uuid"]
        layout = PrefixLayout.for_runner(
            bottle, ManagerUtils.get_runner_path(config.Runner)
        )

        try:
            shutil.copytree(
                _path,
                bottle,
                symlinks=True,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns(".*", "template.yml"),
                ignore_dangling_symlinks=True,
            )
        except (FileNotFoundError, shutil.Error):
            logging.error(f"Failed to unpack template: {template['uuid']}")
            return False

        # A template can come from the other runner, and an old one can carry
        # a pfx link that points at the bottle itself. Put the tree where this
        # bottle's runner needs it instead of trusting the cached shape.
        try:
            layout.after_template()
        except PrefixError as error:
            logging.error(f"Failed to prepare the template prefix: {error}")
            return False

        logging.info("Template unpacked successfully!")
        return True
