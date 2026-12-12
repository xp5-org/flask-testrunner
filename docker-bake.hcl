// Composes the base + selected components into the final image.
//   docker buildx bake                      -> all components
//   COMPONENTS=86box,simh docker buildx bake
// Every component with a docker/<name>.Dockerfile is a bake target; only the
// selected ones are wired into the final image, the rest are bound to
// docker/empty.Dockerfile, so unselected builds never run.

variable "COMPONENTS" { default = "all" }
variable "APT_PROXY" { default = "" }
variable "QEMU_VERSION" { default = "latest" }
variable "TAG" { default = "xp5-rdp-test:latest" }
variable "BASE_TAG" { default = "xp5-rdp-testbase:latest" }

locals {
  // all valid names; simh/dosbox/verilator/eda are apt-only (no Dockerfile)
  all      = ["qemu", "simh", "dosbox", "86box", "retro68", "verilator", "eda", "basilisk", "watcom", "ps2sdk", "pcsx2", "nxdk", "xemu"]
  selected = COMPONENTS == "all" ? local.all : split(",", COMPONENTS)
  // components that have a docker/<name>.Dockerfile
  built    = ["qemu", "86box", "retro68", "basilisk", "watcom", "ps2sdk", "pcsx2", "nxdk", "xemu"]
}

group "default" {
  targets = ["final"]
}

target "base" {
  dockerfile = "Dockerfile.base"
  context    = "."
  args       = { APT_PROXY = APT_PROXY }
  tags       = [BASE_TAG]
}

target "empty" {
  dockerfile = "docker/empty.Dockerfile"
  context    = "."
}

target "comp" {
  name       = "comp-${c}"
  matrix     = { c = ["qemu", "86box", "retro68", "basilisk", "watcom", "ps2sdk", "pcsx2", "nxdk", "xemu"] }
  dockerfile = "docker/${c}.Dockerfile"
  context    = "."
  contexts   = { base = "target:base" }
  args       = c == "qemu" ? { APT_PROXY = APT_PROXY, QEMU_VERSION = QEMU_VERSION } : { APT_PROXY = APT_PROXY }
}

target "final" {
  dockerfile = "Dockerfile"
  context    = "."
  contexts = merge(
    { base = "target:base" },
    { for c in local.built : "ctx-${c}" => contains(local.selected, "all") || contains(local.selected, c) ? "target:comp-${c}" : "target:empty" }
  )
  args = { COMPONENTS = join(",", local.selected), APT_PROXY = APT_PROXY }
  tags = [TAG]
}
