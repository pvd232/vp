#!/usr/bin/env bash
# Review first. Never pass a tunnel credential. TUNNEL is a secret name.

set -euo pipefail
P=${PROJECT:?}
test "$(gcloud config get-value project)" = "$P"
case "${1:-}" in
  gateway)
    : "${TUNNEL:?}"
    stack=(--stack-type=IPV4_IPV6 --ipv6-access-type=EXTERNAL)
    if [[ ${IPV4_ONLY:-0} == 1 ]]; then stack=(--stack-type=IPV4_ONLY); fi
    sa=vp-gateway@$P.iam.gserviceaccount.com
    gcloud iam service-accounts create vp-gateway --display-name='VP private worker SSH gateway'
    gcloud iam roles create vpGatewayRead --project=$P --title='VP gateway IAP instance lookup' --permissions=compute.instances.get,compute.instances.list --stage=GA
    gcloud projects add-iam-policy-binding "$P" --member="serviceAccount:$sa" --role="projects/$P/roles/vpGatewayRead" --condition=None --format=none
    gcloud projects add-iam-policy-binding "$P" --member="serviceAccount:$sa" --role=roles/iap.tunnelResourceAccessor --condition='expression=destination.port == 22,title=vpGatewaySSH' --format=none
    gcloud secrets add-iam-policy-binding "$TUNNEL" --member="serviceAccount:$sa" --role=roles/secretmanager.secretAccessor --format=none
    gcloud compute networks create vp-gateway --subnet-mode=custom
    gcloud compute networks subnets create vp-gateway --network=vp-gateway --region=us-central1 --range=10.124.252.0/28 "${stack[@]}" --enable-private-ip-google-access
    gcloud compute firewall-rules create vp-gateway-iap --network=vp-gateway --direction=INGRESS --allow=tcp:22 --source-ranges=35.235.240.0/20 --target-service-accounts=vp-gateway@$P.iam.gserviceaccount.com
    gcloud compute routers create vp-gateway --network=vp-gateway --region=us-central1
    gcloud compute routers nats create vp-gateway --router=vp-gateway --region=us-central1 --nat-custom-subnet-ip-ranges=vp-gateway --auto-allocate-nat-external-ips
    ;;
  subnets)
    test ! -e before.csv || { echo "Preserve the existing subnet backup first." >&2; exit 1; }
    gcloud compute networks subnets list --network=default \
      --format='csv(name,region.basename(),privateIpGoogleAccess)' > before.csv
    tail -n +2 before.csv | while IFS=, read -r subnet region enabled; do
      if [ "$subnet" = default ] && [ "$enabled" != True ]; then
        gcloud compute networks subnets update "$subnet" --region="$region" \
          --enable-private-ip-google-access
      fi
    done
    ;;
  *) echo "Choose gateway or subnets" >&2; exit 2 ;;
esac
