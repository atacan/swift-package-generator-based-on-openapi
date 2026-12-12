"""Main CLI entry point for the Swift OpenAPI Bootstrapper."""

from pathlib import Path

import typer
from rich.console import Console
from typer.core import TyperGroup

from bootstrapper.config import (
    CONFIG_FILENAME,
    ProjectConfig,
    check_name_mismatch,
    load_config,
    save_config,
)
from bootstrapper.generators.security import generate_authentication_middleware
from bootstrapper.generators.swift import ensure_package_structure, run_openapi_generator
from bootstrapper.generators.templates import generate_config_files
from bootstrapper.transformers.manager import transform_spec
from bootstrapper.transformers.op99_overlay import apply_overlay, apply_overlay_file

ROOT_OPTIONS = {"--help", "-h", "--install-completion", "--show-completion"}


class BootstrapDefaultGroup(TyperGroup):
    """Route legacy root invocations to the bootstrap command."""

    def parse_args(self, ctx, args):
        if args and args[0] not in self.commands and args[0] not in ROOT_OPTIONS:
            args.insert(0, "bootstrap")
        return super().parse_args(ctx, args)


app = typer.Typer(
    name="swift-bootstrapper",
    cls=BootstrapDefaultGroup,
    help="Bootstrap and maintain Swift Packages based on OpenAPI specifications",
)
console = Console()


def find_original_openapi(target_dir: Path) -> Path | None:
    """
    Find the original OpenAPI specification file in the target directory.

    Looks for files in this order:
    1. original_openapi.yaml
    2. original_openapi.yml
    3. original_openapi.json

    Args:
        target_dir: Directory to search in

    Returns:
        Path to the found file, or None if not found
    """
    for name in ["original_openapi.yaml", "original_openapi.yml", "original_openapi.json"]:
        path = target_dir / name
        if path.exists():
            return path
    return None


def derive_project_name(target_dir: Path) -> str:
    """
    Derive the Swift package name from the target directory name.

    Args:
        target_dir: The directory path

    Returns:
        Sanitized project name (removes special characters, converts to PascalCase)
    """
    # Get the directory name
    dir_name = target_dir.resolve().name

    # Remove special characters and convert to PascalCase
    # Preserve existing uppercase letters while capitalizing first letter of each word
    words = dir_name.replace("-", " ").replace("_", " ").split()

    # Capitalize first letter of each word without lowercasing the rest
    # This preserves names like "AssemblyAI" correctly
    project_name = "".join(word[0].upper() + word[1:] if word else "" for word in words)

    return project_name or "SwiftAPIWrapper"


def resolve_project_name(
    target_dir: Path,
    cli_name: str | None,
    config: ProjectConfig,
) -> tuple[str, str]:
    """
    Resolve the project name based on priority order.

    Priority: CLI argument > config file > derived from folder

    Returns:
        Tuple of (resolved_name, source) where source describes origin
    """
    if cli_name:
        return cli_name, "CLI argument"

    if config.package_name:
        return config.package_name, "config file"

    derived = derive_project_name(target_dir)
    return derived, "auto-derived from directory"


@app.command(name="bootstrap")
def bootstrap(
    target_dir: str = typer.Argument(
        ".",
        help="Path to the directory containing original_openapi.yaml/json",
    ),
    project_name: str = typer.Option(
        None,
        "--name",
        "-n",
        help="Name for the Swift package (auto-derived from directory if not specified)",
    ),
) -> None:
    """Bootstrap a Swift package from an OpenAPI specification.

    This command will:
    1. Find the original_openapi file in the target directory
    2. Apply transformations to create a clean openapi file
    3. Set up the Swift package structure
    4. Run the OpenAPI generator to create Swift code
    """
    # Convert to Path and resolve
    target_path = Path(target_dir).resolve()

    # Display header
    console.print()
    console.print("[bold blue]Swift OpenAPI Bootstrapper[/bold blue]")
    console.print(f"[dim]Target directory: {target_path}[/dim]")
    console.print()

    # Step 1: Find original_openapi file
    with console.status("[bold yellow]Searching for original_openapi file..."):
        original_openapi = find_original_openapi(target_path)

    if not original_openapi:
        console.print(
            "[bold red]✗[/bold red] Error: Could not find original_openapi.yaml, "
            "original_openapi.yml, or original_openapi.json"
        )
        raise typer.Exit(1)

    console.print(f"[bold green]✓[/bold green] Found: {original_openapi.name}")

    # Load existing config (if any)
    config = load_config(target_path)

    # Resolve project name with priority: CLI > config > derived
    project_name, name_source = resolve_project_name(target_path, project_name, config)

    # Check for mismatch with existing Package.swift
    mismatch = check_name_mismatch(target_path, project_name)
    if mismatch:
        console.print()
        console.print("[bold yellow]⚠ Warning: Package name mismatch detected[/bold yellow]")
        console.print(f"  Config file says: {mismatch.config_name}")
        console.print(f"  Package.swift uses: {mismatch.package_swift_name}")
        console.print("  Existing files will NOT be renamed. Using Package.swift name.")
        console.print("  To rename, manually update Package.swift and directory names.")
        console.print()
        # Use the existing Package.swift name
        project_name = mismatch.package_swift_name
        name_source = "existing Package.swift"

    console.print(f"[dim]Project name: {project_name} ({name_source})[/dim]")

    # Update config with resolved name for saving
    config.package_name = project_name

    # Step 2: Process specification (apply transformations)
    output_file = target_path / f"openapi{original_openapi.suffix}"

    console.print("[bold yellow]Applying transformations...[/bold yellow]")
    try:
        transform_spec(original_openapi, output_file, console=console)
    except Exception as e:
        console.print(f"[bold red]✗[/bold red] Failed to transform spec: {e}")
        raise typer.Exit(1)

    console.print(
        f"[bold green]✓[/bold green] Transformed specification written to: {output_file.name}"
    )

    # Step 3: Ensure package structure
    with console.status("[bold yellow]Setting up Swift package structure..."):
        try:
            structure_results = ensure_package_structure(target_path, project_name)
        except Exception as e:
            console.print(f"[bold red]✗[/bold red] Failed to create package structure: {e}")
            raise typer.Exit(1)

    # Report what was created
    if structure_results["package_swift"]:
        console.print("[bold green]✓[/bold green] Created Package.swift")
    else:
        console.print("[bold blue]✓[/bold blue] Package.swift already exists (preserved)")
        manifest = (target_path / "Package.swift").read_text(encoding="utf-8")
        if "traits:" not in manifest or any(
            f'"{trait}"' not in manifest for trait in ("URLSession", "AsyncHTTPClient")
        ):
            console.print(
                "[bold yellow]![/bold yellow] Existing manifest needs a manual update "
                "to configure the URLSession and AsyncHTTPClient package traits. "
                "See MIGRATION.md in the bootstrapper repository for instructions."
            )

    # Report Swift file creation
    if any(
        [
            structure_results.get("types_file"),
            structure_results.get("client_file"),
            structure_results.get("tests_file"),
        ]
    ):
        console.print("[bold green]✓[/bold green] Created initial Swift files")

    # Step 3.5: Generate config files (Makefile, .gitignore, .env, generator configs)
    with console.status("[bold yellow]Generating config files..."):
        try:
            config_results = generate_config_files(
                target_path, project_name, file_format=original_openapi.suffix
            )
        except Exception as e:
            console.print(f"[bold red]✗[/bold red] Failed to generate config files: {e}")
            raise typer.Exit(1)

    # Report which config files were created
    created_configs = [name for name, created in config_results.items() if created]
    if created_configs:
        config_names = ", ".join(created_configs)
        console.print(f"[bold green]✓[/bold green] Generated config files: {config_names}")
    else:
        console.print("[bold blue]✓[/bold blue] Config files already exist (preserved)")

    if config_results.get(".pre-commit-config.yaml"):
        console.print(
            "[bold yellow]![/bold yellow] Secret scanning setup: install pre-commit "
            "([bold]brew install pre-commit[/bold]), then run "
            "[bold]pre-commit install[/bold] in the target repository."
        )

    console.print(
        "[bold yellow]![/bold yellow] Skills setup is manual. "
        "Run [bold]npx skills add atacan/agentic-coding-files --skill openapi-overlay[/bold] "
        "to install the latest skills."
    )
    console.print(
        "[dim]The installer is interactive, so choose which skills to install "
        "and where during the prompt.[/dim]"
    )

    # Save the project config file (if it doesn't exist)
    config_created = save_config(target_path, config)
    if config_created:
        console.print(f"[bold green]✓[/bold green] Created {CONFIG_FILENAME}")
    else:
        console.print(f"[bold blue]✓[/bold blue] {CONFIG_FILENAME} already exists (preserved)")

    console.print(
        f"[bold green]✓[/bold green] Created directory structure "
        f"(Types: {structure_results['types_dir']}, "
        f"Client: {structure_results['client_dir']}, "
        f"Tests: {structure_results['tests_dir']})"
    )

    # Step 3.6: Apply overlay if it exists and has actions
    with console.status("[bold yellow]Applying overlay..."):
        try:
            overlay_results = apply_overlay(target_path, openapi_file=output_file.name)
        except Exception as e:
            console.print(f"[bold red]✗[/bold red] Failed to apply overlay: {e}")
            raise typer.Exit(1)

    # Report results (only show if applied or failed, silent skip for empty overlay)
    if overlay_results["applied"]:
        console.print(f"[bold green]✓[/bold green] {overlay_results['reason']}")
    elif not overlay_results["skipped"]:
        # Only show warning if it was attempted but failed
        console.print(f"[bold yellow]![/bold yellow] Overlay: {overlay_results['reason']}")
    # Silent skip when overlay has no actions (normal/expected case)

    # Step 3.7: Generate AuthenticationMiddleware if security schemes defined
    with console.status("[bold yellow]Analyzing security schemes..."):
        try:
            auth_results = generate_authentication_middleware(
                target_path, project_name, openapi_file=output_file.name
            )
        except Exception as e:
            console.print(f"[bold red]✗[/bold red] Failed to analyze security: {e}")
            raise typer.Exit(1)

    # Report results
    if auth_results["generated"]:
        console.print(
            f"[bold green]✓[/bold green] Generated AuthenticationMiddleware.swift "
            f"({auth_results['reason']})"
        )
    elif "already exists" in auth_results["reason"]:
        console.print(
            "[bold blue]✓[/bold blue] AuthenticationMiddleware.swift already exists (preserved)"
        )
    if auth_results.get("metadata_updated"):
        console.print("[bold green]✓[/bold green] Updated operation authentication requirements")
    if auth_results.get("unsupported_schemes"):
        names = ", ".join(auth_results["unsupported_schemes"])
        console.print(
            f"[bold yellow]⚠[/bold yellow] Unsupported security scheme(s): [{names}]. "
            "Only HTTP Bearer and API Key in header are supported by shared authentication. "
            "Use the generated Client's transport/middlewares initializer "
            "for custom authentication."
        )

    # Step 4: Run OpenAPI generator
    with console.status("[bold yellow]Running Swift OpenAPI Generator..."):
        try:
            generator_results = run_openapi_generator(
                target_path, project_name, openapi_file=output_file.name
            )
        except Exception as e:
            console.print(f"[bold red]✗[/bold red] Failed to run generator: {e}")
            raise typer.Exit(1)

    # Print diagnostics as plain text so Swift messages containing brackets are preserved.
    for name, status_key, error_key in (
        ("Types", "types_generated", "types_error"),
        ("Client", "client_generated", "client_error"),
    ):
        if generator_results[status_key]:
            console.print(f"[bold green]✓[/bold green] Generated {name}")
        else:
            console.print(f"[bold red]✗[/bold red] {name} generation failed")
            console.print(
                generator_results.get(error_key, "No generator diagnostics were provided."),
                markup=False,
                highlight=False,
                soft_wrap=True,
            )

    if not (generator_results["types_generated"] and generator_results["client_generated"]):
        console.print(
            "[bold red]✗ Bootstrap failed: Swift code generation did not complete.[/bold red]"
        )
        raise typer.Exit(1)

    # Final success message
    console.print()
    console.print(f"[bold green]✓ Success![/bold green] {project_name} is ready.")
    console.print(f"[dim]Open {target_path}/Package.swift to begin.[/dim]")
    console.print()


@app.command(name="transform")
def transform_openapi(
    input_path: str = typer.Argument(
        ...,
        help="Path to the input OpenAPI specification file",
    ),
    output_path: str = typer.Argument(
        ...,
        help="Path where the transformed OpenAPI specification will be written",
    ),
    overlay_path: str | None = typer.Option(
        None,
        "--overlay",
        "-o",
        help=(
            "Optional OpenAPI overlay file to apply after automated transformations "
            "(requires Speakeasy's openapi CLI)"
        ),
    ),
) -> None:
    """Transform an OpenAPI specification without creating a Swift package."""
    input_file = Path(input_path).resolve()
    output_file = Path(output_path).resolve()
    overlay_file = Path(overlay_path).resolve() if overlay_path else None

    console.print()
    console.print("[bold blue]OpenAPI Transformer[/bold blue]")
    console.print(f"[dim]Input: {input_file}[/dim]")
    console.print(f"[dim]Output: {output_file}[/dim]")
    console.print()

    console.print("[bold yellow]Applying transformations...[/bold yellow]")
    try:
        transform_spec(input_file, output_file, console=console)
    except Exception as e:
        console.print(f"[bold red]✗[/bold red] Failed to transform spec: {e}")
        raise typer.Exit(1)

    console.print(f"[bold green]✓[/bold green] Transformed specification written to: {output_file}")

    if overlay_file:
        with console.status("[bold yellow]Applying overlay..."):
            overlay_results = apply_overlay_file(output_file, overlay_file)

        if overlay_results["applied"]:
            console.print(f"[bold green]✓[/bold green] {overlay_results['reason']}")
        elif overlay_results["skipped"]:
            console.print(f"[bold blue]✓[/bold blue] Overlay skipped: {overlay_results['reason']}")
        else:
            console.print(
                f"[bold red]✗[/bold red] Failed to apply overlay: {overlay_results['reason']}"
            )
            raise typer.Exit(1)
    else:
        console.print("[dim]No overlay provided.[/dim]")

    console.print()
    console.print("[bold green]✓ Success![/bold green] OpenAPI specification transformed.")
    console.print()


if __name__ == "__main__":
    app()
