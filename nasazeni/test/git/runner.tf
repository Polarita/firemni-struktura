resource "incus_instance" "runner" {
  name     = "gitea-runner-test"
  image    = "local:0feacf077c306d8c1fe37b18ee14154d21100fa39ddc99bf8b48dd6c43141a50"
  profiles = ["default", "app_internal"]
  config = {
    "boot.autostart"     = "false"
    "limits.cpu"         = "2"
    "limits.memory"      = "1536MiB"
    "limits.memory.swap" = "false"
    "limits.processes"   = "1024"
    "user.polarita.role" = "gitea-runner-test"
  }
  device {
    name = "eth0"
    type = "nic"
    properties = {
      network                   = "app_internal"
      host_name                 = "polrunner0"
      "ipv4.address"            = "10.239.32.14"
      "security.ipv4_filtering" = "true"
      "security.ipv6_filtering" = "true"
      "security.mac_filtering"  = "true"
    }
  }
  device {
    name = "wheels"
    type = "disk"
    properties = {
      source   = "/srv/polarita/infra/gitea-runner-test/podklady/wheels"
      path     = "/opt/polarita-wheels"
      readonly = "true"
    }
  }
  device {
    name = "prohlizec"
    type = "disk"
    properties = {
      source   = "/srv/polarita/infra/gitea-runner-test/podklady/prohlizec"
      path     = "/opt/polarita-prohlizec"
      readonly = "true"
    }
  }
  device {
    name = "aigis"
    type = "disk"
    properties = {
      source   = "/srv/polarita/infra/gitea-runner-test/podklady/aigis"
      path     = "/opt/polarita-aigis"
      readonly = "true"
    }
  }
  device {
    name = "e2e-deps"
    type = "disk"
    properties = {
      source   = "/srv/polarita/infra/gitea-runner-test/podklady/e2e-deps"
      path     = "/opt/polarita-e2e-deps"
      readonly = "true"
    }
  }
  device {
    name = "nodejs"
    type = "disk"
    properties = {
      source   = "/srv/polarita/infra/medusa-test/distribuce/node-v26.13.1-linux-x64"
      path     = "/opt/node"
      readonly = "true"
    }
  }
  device {
    name = "s6-vault"
    type = "disk"
    properties = {
      source = "/srv/polarita/vault/07-IT-a-Architektura/ziva-prirucka"
      path   = "/srv/polarita/vault/07-IT-a-Architektura"
    }
  }
}
