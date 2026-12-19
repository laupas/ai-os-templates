from dependency_injector import containers, providers
from graph_client import GraphClient
from graph_settings import GraphSettings
from graph_tools import GraphTools
from token_source import TokenSource


class Container(containers.DeclarativeContainer):
    """Wires the connector: `config` holds `token`, `token_file` and `root`."""

    config = providers.Configuration()
    settings = providers.Singleton(GraphSettings.from_environment)
    tokens = providers.Singleton(TokenSource, token=config.token, token_file=config.token_file)
    client = providers.Singleton(GraphClient, tokens=tokens, root=config.root)
    tools = providers.Singleton(GraphTools, client=client, tokens=tokens, settings=settings)
