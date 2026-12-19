package trivy

# Python 3.14-alpine index sha256:9d944bbbe74e157fd2489f44c5217fdf29c5edde90a11f1a99626570ae0ce193.
# This inspected linux/amd64 layer contains pip's SBOM reporting setuptools
# 70.3.0. Reassess after any base image update.
inspected_layers := {
    "sha256:9b413cd7c7ac04a4dcf27f12fb02aaccc44a7af97bcc2439fc3bb14350b01130",
}

# pip vendors only pkg_resources from setuptools, not the affected
# PackageIndex, sdist builder, or Windows wheel installation implementation.
inspected_findings := {
    "CVE-2025-47273",
    "CVE-2026-59890",
    "GHSA-xmj3-9gf7-h52w",
}

default ignore = false

ignore {
    input.Type == "vulnerability"
    input.PkgIdentifier.BOMRef == "pkg:pypi/setuptools@70.3.0"
    inspected_layers[input.Layer.DiffID]
    inspected_findings[input.VulnerabilityID]
}
