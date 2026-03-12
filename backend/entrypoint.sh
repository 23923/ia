#!/bin/sh
# Résoudre les noms Docker internes AVANT d'écraser resolv.conf
# (Docker DNS 127.0.0.11 fonctionne encore à ce stade)
OWUI_IP=$(getent hosts open-webui 2>/dev/null | awk '{print $1}' | head -1)
CHROMA_IP=$(getent hosts chromadb 2>/dev/null | awk '{print $1}' | head -1)
OLLAMA_IP=$(getent hosts ollama 2>/dev/null | awk '{print $1}' | head -1)

echo "[entrypoint] IPs internes : open-webui=$OWUI_IP chromadb=$CHROMA_IP ollama=$OLLAMA_IP"

# Ajouter les IPs dans /etc/hosts (prioritaire sur DNS)
[ -n "$OWUI_IP" ]   && echo "$OWUI_IP   open-webui"  >> /etc/hosts
[ -n "$CHROMA_IP" ] && echo "$CHROMA_IP chromadb"    >> /etc/hosts
[ -n "$OLLAMA_IP" ] && echo "$OLLAMA_IP ollama"      >> /etc/hosts

# Remplacer le resolver Docker (qui bloque googleusercontent.com) par 8.8.8.8
echo "nameserver 8.8.8.8"  > /etc/resolv.conf
echo "nameserver 8.8.4.4" >> /etc/resolv.conf
echo "search ."            >> /etc/resolv.conf

echo "[entrypoint] DNS : 8.8.8.8 / 8.8.4.4 + noms internes dans /etc/hosts"
exec python3 app.py
