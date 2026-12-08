# Tauri sidecar plan

This directory is a Tauri v2 layout for a later Windows shell. It was not compiled, and no installer was produced.

The intended sidecar is the PyInstaller binary named `binaries/spy-0dte-paper`. That directory is gitignored and is empty until a Windows build copies the exe there and renames it with the Tauri target triple, as described at https://v2.tauri.app/develop/sidecar/.

The shell only hosts the dashboard. It does not add a live order route.
