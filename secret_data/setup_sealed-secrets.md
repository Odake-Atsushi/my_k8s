# sealed-secrets-v0.41.2

# Cluster-side
microk8s kubectl apply -f https://github.com/bitnami/sealed-secrets/releases/download/v0.41.2/controller.yaml

# Client-side
curl -OL "https://github.com/bitnami/sealed-secrets/releases/download/v0.41.2/kubeseal-0.41.2-linux-amd64.tar.gz"
tar -xvzf kubeseal-0.41.2-linux-amd64.tar.gz kubeseal
sudo install -m 755 kubeseal /usr/local/bin/kubeseal


# 暗号化ファイル作成
kubeseal --secret-file "対象ファイル" --format yaml > secrets_data.yaml

# バックアップ
kubectl get secret -n kube-system -l sealedsecrets.bitnami.com/sealed-secrets-key -o yaml > main.key

# 復旧
kubectl apply -f main.key
kubectl delete pod -n kube-system -l name=sealed-secrets-controller

# error: invalid configuration: no configuration has been provided, try setting KUBERNETES_MASTER environment variable
microk8s.kubectl config view --raw > $HOME/.kube/config