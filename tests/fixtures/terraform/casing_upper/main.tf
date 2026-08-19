# Byte-for-byte the casing_camel module except for the resource label case and
# the two values, which is exactly the conflict the detector has to see.
resource "kubernetes_deployment" "CARTSERVICE" {
  spec {
    replicas = 9

    template {
      spec {
        container {
          name = "server"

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
