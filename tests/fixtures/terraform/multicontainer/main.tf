resource "kubernetes_deployment" "adservice" {
  spec {
    template {
      spec {
        container {
          name = "server"
          resources {
            limits {
              cpu = "300m"
            }
          }
        }

        container {
          name = "sidecar"
          resources {
            limits {
              cpu = "100m"
            }
          }
        }
      }
    }
  }
}
