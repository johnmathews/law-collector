# ADR-0013: The package is named `lawc` under the working name law-collector

**Status:** Accepted. **Date:** 2026-12-14. **Deciders:** the owner.

> Purpose
>
> Records the names the code uses while the product has none.

## 1. Context

The owner has not chosen a product name. The code needs a package name from the first commit.

## 2. Decision

- The Python package and the command-line tool are `lawc`.
- The repository is `law-collector`, the working name, and its image is `ghcr.io/johnmathews/law-collector`.

## 3. Consequences

- Renaming later is mechanical: the package, the CLI, the image name and the docs.
- The public hostname waits for the product name (W18 in the M1 plan).

## 4. Alternatives considered

- **Waiting for the product name:** blocks the build for no gain, since a rename is cheap.
