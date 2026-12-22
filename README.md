# Jellyfin · Historique privé

![Historique Jellyfin](custom_components/maison_jellyfin/brand/icon.png)

Cette intégration Home Assistant conserve localement un historique des transcodages, même après rotation des journaux Jellyfin. Elle lit les sessions et prépare un rapport pour les administrateurs. Elle ne modifie ni les médias ni les paramètres du serveur.

## Installation

1. Configurer une seule instance de l’intégration officielle Jellyfin avec un compte qui peut consulter les journaux du serveur.
2. Ajouter ce dépôt dans Marketplace, catégorie **Intégration**, puis installer et sauvegarder la configuration.
3. Ajouter ce bloc dans `configuration.yaml` puis vérifier la configuration et redémarrer Home Assistant.

```yaml
maison_jellyfin:
```

## Utilisation

Le composant fournit deux commandes WebSocket réservées aux administrateurs de Home Assistant. Il ne crée pas de tableau de bord. Dans une carte personnalisée disposant de l’objet `hass`, utiliser par exemple ces appels.

```js
const rapport = await hass.callWS({type: "maison_jellyfin/rapport"});
const lectures = await hass.callWS({type: "maison_jellyfin/direct"});
```

La collecte démarre après 45 secondes et tourne toutes les 30 minutes. Les journaux déjà supprimés et les périodes sans collecte peuvent manquer. Le composant dépend des interfaces internes de l’intégration Jellyfin et du format des journaux.

Les historiques de lecture sont privés. Protéger les sauvegardes de Home Assistant. Ne jamais joindre de jetons, de journaux bruts ou de fichiers de stockage aux tickets publics.

## Tests

Exécuter `python -m unittest discover` à la racine du dépôt. Les tests utilisent des données fictives.
