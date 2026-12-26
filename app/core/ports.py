"""Protocols for every external dependency.

Boundary: interface declarations only. This module imports nothing from third-party
packages and nothing from the rest of the application, so a consumer can depend on an
interface without pulling in its implementation -- an agent node asking for a sandbox must
not drag the Docker client into the import graph, and the API must not import either.

Each port has exactly one real implementation and one fake used by tests:

    SandboxRunner            app/sandbox/docker_runner.py
    DependencyMaterializer   app/sandbox/deps.py
    LLMClient                app/agent/llm_client.py
    GitHubGateway            app/services/github_client.py
    SourceFetcher            app/services/git_checkout.py
    Clock                    standard library wrapper
"""
