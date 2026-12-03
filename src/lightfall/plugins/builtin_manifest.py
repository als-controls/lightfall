"""Built-in plugin manifest for NCS core plugins.

This manifest contains plugins that are part of the NCS core distribution.
It is loaded directly by the application, not via entry points.
"""

from __future__ import annotations

import sys

from lightfall.plugins.manifest import PluginEntry, PluginManifest

builtin_manifest = PluginManifest(
    name="lightfall.builtin",
    version="1.0.0",
    description="Built-in NCS plugins",
    plugins=[
        # Theme plugins - preload before appearance settings
        PluginEntry(
            type_name="theme",
            name="light",
            import_path="lightfall.ui.theme.builtin:LightThemePlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="theme",
            name="slate",
            import_path="lightfall.ui.theme.builtin:SlateThemePlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="theme",
            name="darkblue",
            import_path="lightfall.ui.theme.builtin:DarkBlueThemePlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="theme",
            name="islands",
            import_path="lightfall.ui.theme.builtin:IslandsThemePlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="theme",
            name="catppuccin_mocha",
            import_path="lightfall.ui.theme.builtin:CatppuccinMochaThemePlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="theme",
            name="eldritch",
            import_path="lightfall.ui.theme.builtin:EldritchThemePlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="theme",
            name="evangelion",
            import_path="lightfall.ui.theme.builtin:EvangelionThemePlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="theme",
            name="ayaka",
            import_path="lightfall.ui.theme.builtin:AyakaThemePlugin",
            preload=True,
        ),
        # Appearance settings - preload to apply theme before window
        PluginEntry(
            type_name="settings",
            name="appearance",
            import_path="lightfall.ui.preferences.builtin:AppearanceSettingsPlugin",
            preload=True,
        ),
        # Network proxy settings - preload to configure WebEngine before any QWebEngineView
        PluginEntry(
            type_name="settings",
            name="proxy",
            import_path="lightfall.ui.preferences.proxy_settings:ProxySettingsPlugin",
            preload=True,
        ),
        # User Profile settings (avatar + identity preview)
        PluginEntry(
            type_name="settings",
            name="user_profile",
            import_path="lightfall.ui.preferences.user_profile_settings:UserProfileSettingsPlugin",
        ),
        # Login & Session settings
        PluginEntry(
            type_name="settings",
            name="login",
            import_path="lightfall.ui.preferences.login_settings:LoginSettingsPlugin",
        ),
        PluginEntry(
            type_name="settings",
            name="github",
            import_path="lightfall.ui.preferences.github_settings:GitHubSettingsPlugin",
        ),
        # External tools settings (for code navigation)
        PluginEntry(
            type_name="settings",
            name="external_tools",
            import_path="lightfall.ui.preferences.editor_settings:ExternalToolsSettingsPlugin",
        ),
        # Device settings
        PluginEntry(
            type_name="settings",
            name="devices",
            import_path="lightfall.ui.preferences.device_settings:DeviceSettingsPlugin",
        ),
        # Tiled settings
        PluginEntry(
            type_name="settings",
            name="tiled",
            import_path="lightfall.ui.preferences.tiled_settings:TiledSettingsPlugin",
        ),
        # Logbook backend settings
        PluginEntry(
            type_name="settings",
            name="logbook",
            import_path="lightfall.ui.preferences.logbook_settings:LogbookSettingsPlugin",
        ),
        # Scoped settings (read-only view, phase 4a)
        PluginEntry(
            type_name="settings",
            name="scopes",
            import_path="lightfall.ui.preferences.scopes_settings:ScopesSettingsPlugin",
        ),
        # Setting-key review (facility admins approve / reject / revoke)
        PluginEntry(
            type_name="settings",
            name="setting_keys",
            import_path="lightfall.ui.preferences.setting_keys_settings:SettingKeysSettingsPlugin",
        ),
        # IPC settings
        PluginEntry(
            type_name="settings",
            name="ipc",
            import_path="lightfall.ui.preferences.ipc_settings:IPCSettingsPlugin",
        ),
        # Claude settings
        PluginEntry(
            type_name="settings",
            name="claude",
            import_path="lightfall.ui.preferences.claude_settings:ClaudeSettingsPlugin",
        ),
        # Claude agent plugin settings (enable/disable ToolPlugin instances)
        PluginEntry(
            type_name="settings",
            name="claude_tools",
            import_path="lightfall.ui.preferences.tool_settings:ClaudeToolsSettingsPlugin",
        ),
        # Monitor settings (enable/disable MonitorPlugin feeds, advisor, tick interval)
        PluginEntry(
            type_name="settings",
            name="monitor",
            import_path="lightfall.ui.preferences.monitor_settings:MonitorSettingsPlugin",
        ),
        # Plugin management settings
        PluginEntry(
            type_name="settings",
            name="plugins",
            import_path="lightfall.ui.preferences.plugin_settings:PluginSettingsPlugin",
        ),
        # Visualization settings
        PluginEntry(
            type_name="settings",
            name="visualization",
            import_path="lightfall.ui.preferences.visualization_settings:VisualizationSettingsPlugin",
        ),
        # Engine plugins
        PluginEntry(
            type_name="engine",
            name="bluesky",
            import_path="lightfall.acquire.engine.plugins.bluesky_plugin:BlueskyEnginePlugin",
        ),
        PluginEntry(
            type_name="engine",
            name="mock",
            import_path="lightfall.acquire.engine.plugins.mock_plugin:MockEnginePlugin",
        ),
        # Status bar plugins - loaded dynamically via observer pattern
        # StatusBarManager subscribes to PluginLoader.plugin_loaded signal
        PluginEntry(
            type_name="statusbar",
            name="user_status",
            import_path="lightfall.ui.statusbar.plugins.user_status:UserStatusPlugin",
        ),
        PluginEntry(
            type_name="statusbar",
            name="tiled_status",
            import_path="lightfall.ui.statusbar.plugins.tiled_status:TiledStatusPlugin",
        ),
        PluginEntry(
            type_name="statusbar",
            name="caproxy_lease_status",
            import_path="lightfall.ui.statusbar.plugins.caproxy_lease_status:CaproxyLeaseStatusPlugin",
        ),
        PluginEntry(
            type_name="statusbar",
            name="als_beam_status",
            import_path="lightfall.ui.statusbar.plugins.als_beam_status:ALSBeamStatusPlugin",
        ),
        PluginEntry(
            type_name="statusbar",
            name="thread_status",
            import_path="lightfall.ui.statusbar.plugins.thread_status:ThreadStatusPlugin",
        ),
        PluginEntry(
            type_name="statusbar",
            name="shussebora_status",
            import_path="lightfall.ui.statusbar.plugins.shussebora_status:ShusseboraStatusPlugin",
        ),
        PluginEntry(
            type_name="statusbar",
            name="nats_status",
            import_path="lightfall.ui.statusbar.plugins.nats_status:NatsStatusPlugin",
        ),
        PluginEntry(
            type_name="statusbar",
            name="memory_status",
            import_path="lightfall.ui.statusbar.plugins.memory_status:MemoryStatusPlugin",
        ),
        PluginEntry(
            type_name="statusbar",
            name="updates_status",
            import_path="lightfall.ui.statusbar.plugins.updates_status:UpdatesStatusPlugin",
        ),
        PluginEntry(
            type_name="statusbar",
            name="git_state_status",
            import_path="lightfall.ui.statusbar.plugins.git_state_status:GitStateStatusPlugin",
        ),
        # Agent plugins (skill prompts and/or MCP tool bags).
        # Each contributes via ToolRegistry; per-plugin MCP servers are
        # assembled at agent-construction time in lightfall/claude/agent.py.
        PluginEntry(
            type_name="tool",
            name="alignment",
            import_path="lightfall.plugins.agents.alignment:BeamlineAlignmentAgent",
        ),
        PluginEntry(
            type_name="tool",
            name="plan_design",
            import_path="lightfall.plugins.agents.plan_design:PlanDesignAgent",
        ),
        PluginEntry(
            type_name="tool",
            name="scan_planning",
            import_path="lightfall.plugins.agents.scan_planning:ScanPlanningAgent",
        ),
        PluginEntry(
            type_name="tool",
            name="autonomous_experiment",
            import_path=(
                "lightfall.plugins.agents.autonomous_experiment:"
                "AutonomousExperimentAgent"
            ),
        ),
        PluginEntry(
            type_name="tool",
            name="panel_design",
            import_path="lightfall.plugins.agents.panel_design:PanelDesignAgent",
        ),
        PluginEntry(
            type_name="tool",
            name="panel_builder",
            import_path="lightfall.plugins.agents.panel_builder:PanelBuilderAgent",
        ),
        PluginEntry(
            type_name="tool",
            name="device_tools",
            import_path="lightfall.plugins.agents.device_tools:DeviceToolsAgent",
        ),
        PluginEntry(
            type_name="tool",
            name="plan_tools",
            import_path="lightfall.plugins.agents.plan_tools:PlanToolsAgent",
        ),
        PluginEntry(
            type_name="tool",
            name="checkpoint_tools",
            import_path="lightfall.plugins.agents.checkpoint_tools:CheckpointToolsAgent",
        ),
        PluginEntry(
            type_name="tool",
            name="logbook_tools",
            import_path="lightfall.plugins.agents.logbook_tools:LogbookToolsAgent",
        ),
        PluginEntry(
            type_name="tool",
            name="engine_tools",
            import_path="lightfall.plugins.agents.engine_tools:EngineToolsAgent",
        ),
        PluginEntry(
            type_name="tool",
            name="ipython_tools",
            import_path="lightfall.plugins.agents.ipython_tools:IPythonToolsAgent",
        ),
        PluginEntry(
            type_name="tool",
            name="lightfall_core_tools",
            import_path="lightfall.claude.lightfall_core_tools:LFCoreToolPlugin",
        ),
        # Current-ESAF skill. Beamline read from tiled_beamline preference;
        # strictly now-only (no date parameter). See plugin docstring.
        PluginEntry(
            type_name="tool",
            name="current_esaf",
            import_path="lightfall.plugins.agents.current_esaf:CurrentEsafAgent",
        ),
        # Monitor plugins (proactive measurement feeds).
        PluginEntry(
            type_name="monitor",
            name="acquisition_health",
            import_path=(
                "lightfall.monitor.feeds.acquisition_health:"
                "AcquisitionHealthMonitorPlugin"
            ),
        ),
        PluginEntry(
            type_name="monitor",
            name="beam_status",
            import_path="lightfall.monitor.feeds.beam_status:BeamStatusMonitorPlugin",
        ),
        # Panel plugins - preload to register with PanelRegistry before main window
        PluginEntry(
            type_name="panel",
            name="logbook",
            import_path="lightfall.ui.panels.plugins.logbook_plugin:LogbookPanelPlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="panel",
            name="logbook_entries",
            import_path="lightfall.ui.panels.plugins.logbook_entries_plugin:LogbookEntriesPanelPlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="panel",
            name="devices",
            import_path="lightfall.ui.panels.plugins.device_plugin:DevicePanelPlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="panel",
            name="bluesky",
            import_path="lightfall.ui.panels.plugins.bluesky_plugin:BlueskyPanelPlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="panel",
            name="queue",
            import_path="lightfall.ui.panels.plugins.queue_plugin:QueuePanelPlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="panel",
            name="documents",
            import_path="lightfall.ui.panels.plugins.documents_plugin:DocumentsPanelPlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="panel",
            name="claude",
            import_path="lightfall.ui.panels.plugins.claude_plugin:ClaudePanelPlugin",
            preload=True,  # Preload for metadata; panel instantiation is deferred until clicked
        ),
        PluginEntry(
            type_name="panel",
            name="monitor",
            import_path="lightfall.ui.panels.plugins.monitor_panel_plugin:MonitorPanelPlugin",
            preload=True,  # register metadata; panel instantiated lazily (proactive_init=False)
        ),
        PluginEntry(
            type_name="panel",
            name="checkpoints",
            import_path="lightfall.ui.panels.plugins.checkpoints_plugin:CheckpointsPanelPlugin",
            preload=True,  # register metadata; panel instantiated lazily (proactive_init=False)
        ),
        PluginEntry(
            type_name="panel",
            name="agent_editor",
            import_path="lightfall.ui.panels.agent_editor.plugin:AgentEditorPanelPlugin",
            preload=True,  # register metadata; panel instantiated lazily (proactive_init=False)
        ),
        PluginEntry(
            type_name="panel",
            name="stories",
            import_path="lightfall.ui.panels.stories.plugin:StoriesPanelPlugin",
            preload=True,  # register metadata; panel instantiated lazily (proactive_init=False)
        ),
        PluginEntry(
            type_name="panel",
            name="shared_content",
            import_path="lightfall.ui.panels.plugins.content_panel_plugin:ContentPanelPlugin",
            preload=True,  # register metadata; panel instantiated lazily (proactive_init=False)
        ),
        PluginEntry(
            type_name="panel",
            name="threads",
            import_path="lightfall.ui.panels.plugins.threads_plugin:ThreadsPanelPlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="panel",
            name="shussebora",
            import_path="lightfall.ui.panels.plugins.shussebora_plugin:ShusseboraPanelPlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="panel",
            name="logging",
            import_path="lightfall.ui.panels.plugins.logging_plugin:LoggingPanelPlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="panel",
            name="tiled_browser",
            import_path="lightfall.ui.panels.plugins.tiled_browser_plugin:TiledBrowserPanelPlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="panel",
            name="ipython",
            import_path="lightfall.ui.panels.plugins.ipython_plugin:IPythonPanelPlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="panel",
            name="synoptic",
            import_path="lightfall.ui.panels.plugins.synoptic_plugin:SynopticPanelPlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="panel",
            name="visualization",
            import_path="lightfall.ui.panels.plugins.visualization_plugin:VisualizationPanelPlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="panel",
            name="pipeline_jobs",
            import_path="lightfall.ui.panels.plugins.pipeline_jobs_plugin:PipelineJobsPanelPlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="panel",
            name="pipeline_triggers",
            import_path="lightfall.ui.panels.plugins.pipeline_triggers_plugin:PipelineTriggersPanelPlugin",
            preload=True,
        ),
        # Auth provider plugins. Preloaded so they're registered before the
        # startup login dialog. _setup_auth also registers these early (the
        # dialog can appear before background plugin loading); the loader's
        # auth_provider bridge is idempotent, so listing them here is what
        # makes them appear (and be toggleable) in the Plugins settings page.
        # PAM is appended below only on non-Windows platforms.
        PluginEntry(
            type_name="auth_provider",
            name="keycloak",
            import_path="lightfall.auth.providers.builtin_plugins:KeycloakAuthPlugin",
            preload=True,
        ),
        PluginEntry(
            type_name="auth_provider",
            name="local",
            import_path="lightfall.auth.providers.builtin_plugins:LocalAuthPlugin",
            preload=True,
        ),
    ],
)

# PAM auth is Linux/Unix only (uses the OS identity); never offer it on Windows.
if sys.platform != "win32":
    builtin_manifest.plugins.append(
        PluginEntry(
            type_name="auth_provider",
            name="pam",
            import_path="lightfall.auth.providers.builtin_plugins:PamAuthPlugin",
            preload=True,
        )
    )
