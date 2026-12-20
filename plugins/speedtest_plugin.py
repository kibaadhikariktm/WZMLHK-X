"""Compatibility entry for existing plugin settings. Core owns the handlers."""
from bot.core.plugin_manager import PluginBase, PluginInfo


class SpeedtestPlugin(PluginBase):
    PLUGIN_INFO = PluginInfo(
        name="speedtest_plugin",
        version="1.0.0",
        author="WZML-X",
        description="Speed test is now built into the bot (owner/sudo only)",
        enabled=True,
        handlers=[],
        commands=[],
        dependencies=[],
    )

    async def on_load(self) -> bool:
        from bot import LOGGER

        LOGGER.info("Speedtest plugin loaded")
        return True

    async def on_unload(self) -> bool:
        from bot import LOGGER

        LOGGER.info("Speedtest plugin unloaded")
        return True

    async def on_enable(self) -> bool:
        from bot import LOGGER

        LOGGER.info("Speedtest plugin enabled")
        return True

    async def on_disable(self) -> bool:
        from bot import LOGGER

        LOGGER.info("Speedtest plugin disabled")
        return True
