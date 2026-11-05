set minimum-version := "1.55.0"

# Project-owned commands only. KAGARI 0.1.0 runs as an external, pinned package.
mod project 'just/project/mod.just'
mod? local 'just/local.just'

default:
    @just --list
