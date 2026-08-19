# Same module as casing_upper, differing ONLY in the case of the resource
# label. Terraform treats labels case-sensitively but they name the same
# service, so both branches must produce byte-identical variable names.
resource "kubernetes_deployment" "cartService" {
  spec {
    replicas = 3

    template {
      spec {
        container {
          name = "server"

          resources {
            limits {
              cpu = "500m"
            }
          }
        }
      }
    }
  }
}
