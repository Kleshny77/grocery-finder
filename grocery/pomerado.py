"""Reviewed Pomerado artifacts as async catalog providers; never mint on search."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

from .browser_results import BrowserObservation, validate_observation
from .catalog_results import CatalogObservation, validate_catalog
from .models import SourceResult
from .transport import SITES


class PomeradoCatalog:
    def __init__(self, runtime: Path):
        self.runtime = runtime.resolve()
        self.root = self.runtime.parent
        self.configured = {}
        try:
            data = json.loads((self.runtime / "pomerado-connectors.json").read_text())
            for source, config in data.items():
                if source in SITES and config.get("reviewed") is True:
                    self._artifact(config)
                    self.configured[source] = config
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            pass

    def _artifact(self, config):
        builds = (self.runtime / "pomerado-builds").resolve()
        directory = (builds / config["artifact"]).resolve()
        if not directory.is_relative_to(builds) or directory == builds:
            raise ValueError("Artifact must be inside the private build directory")
        metadata = json.loads((directory / "pomerado.json").read_text())
        names = set(metadata["files"]) | {"pomerado.json", "deployment.json"}
        if metadata.get("signIn", {}).get("recipe"):
            names.add(metadata["signIn"]["recipe"])
        files = sorted(names)
        digest = hashlib.sha256()
        for name in files:
            path = (directory / name).resolve()
            if not path.is_relative_to(directory) or path.stat().st_size > 8 * 1024 * 1024:
                raise ValueError("Invalid artifact file")
            digest.update(name.encode() + b"\0" + path.read_bytes() + b"\0")
        if digest.hexdigest() != config.get("sha256"):
            raise ValueError("Artifact changed after source review")
        deployment = json.loads((directory / "deployment.json").read_text())
        if deployment["request"]["effect"] != "read":
            raise ValueError("Only read-only artifacts are supported")
        return directory

    def registry(self, catalog):
        result = []
        for original in catalog:
            info = dict(original)
            if info["id"] in self.configured:
                info.update(catalog_implemented=True, access_mode="pomerado", agent_browser_primary=False,
                            browser_assist=True, background_connector="pomerado")
            elif info.get("agent_browser_primary"):
                info.update(catalog_implemented=False, access_mode="access_guard",
                            reason="Фоновое подключение не настроено. Прошлые просмотры сайта не являются автоматическим каталогом.")
            elif info["id"] == "vkusvill":
                info["reason"] = "Официальный MCP: общий каталог. Адресная доставка должна подтверждаться отдельно."
            result.append(info)
        return result

    async def search(self, source, req, catalog):
        process = None
        try:
            directory = self._artifact(self.configured[source])
            node = self.root.parent.parent / "work/pomerado-runtime/node_modules/node/bin/node"
            payload = json.dumps({"url": SITES[source], "intent": "Read current address-specific grocery offers",
                                  "query": req.query, "delivery_address": req.location.address}, ensure_ascii=False)
            process = await asyncio.create_subprocess_exec(str(node), str(self.root / "pomerado-run.mjs"), str(directory),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            stdout, _ = await asyncio.wait_for(process.communicate(payload.encode()), timeout=85)
            if process.returncode or len(stdout) > 256000:
                raise ValueError("Background execution failed")
            raw = json.loads(stdout)
            if raw.get("scope") in ("delivery", "store"):
                observation = CatalogObservation.model_validate(raw)
                if observation.source != source:
                    raise ValueError("Wrong source")
                return validate_catalog(observation, req)
            observation = BrowserObservation.model_validate(raw)
            if observation.source != source:
                raise ValueError("Wrong source")
            result = validate_observation(observation, req, catalog, workspace=self.root.parent.parent)
            result.read_method = "pomerado"
            result.message = "Живые данные фонового сценария Pomerado. Модель при поиске не вызывается."
            return result
        except (OSError, ValueError, KeyError, asyncio.TimeoutError):
            return SourceResult(source=source, status="error", read_method="access_check",
                message="Фоновый сценарий не вернул подтверждённый каталог. Окна браузера не открываются.")
        finally:
            if process is not None and process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 12)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
