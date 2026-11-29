import numpy as np
from sklearn.cluster import KMeans
from sklearn.preprocessing import StandardScaler

FEATURES = ("pitch_hz", "sustain_ms", "drop_db")
RANDOM_SEED = 117
N_CLUSTERS = 3


def vectors(rows):
    return np.asarray([[row[feature] for feature in FEATURES] for row in rows], dtype=float)


def fit_model(reference):
    """仅使用参考批拟合标准化器与三簇 K-means，返回可 JSON 持久化的模型产物。"""
    raw_reference = vectors(reference)
    scale = StandardScaler().fit(raw_reference)
    model = KMeans(n_clusters=N_CLUSTERS, random_state=RANDOM_SEED, n_init=16).fit(
        scale.transform(raw_reference)
    )
    # 按簇中心（标准化空间）由低到高定档，保证档号 1/2/3 对应低/中/高音色簇。
    ordered_centers = sorted(range(N_CLUSTERS), key=lambda i: tuple(model.cluster_centers_[i]))
    band_by_label = {int(label): rank + 1 for rank, label in enumerate(ordered_centers)}
    centroids = [
        {"band": band_by_label[label],
         **dict(zip(FEATURES, np.round(values, 3).tolist(), strict=True))}
        for label, values in enumerate(scale.inverse_transform(model.cluster_centers_))
    ]
    return {
        "features": list(FEATURES),
        "seed": RANDOM_SEED,
        "n_clusters": N_CLUSTERS,
        "scaler_mean": scale.mean_.round(6).tolist(),
        "scaler_scale": scale.scale_.round(6).tolist(),
        "centers_standard": model.cluster_centers_.round(6).tolist(),
        "band_by_label": band_by_label,
        "reference_count": len(reference),
        "inertia": round(float(model.inertia_), 5),
        "centroids": sorted(centroids, key=lambda center: center["band"]),
    }


def classify_with_artifact(artifact, production):
    """用已持久化的模型产物对生产批推断，不重新拟合。"""
    mean = np.asarray(artifact["scaler_mean"], dtype=float)
    scale_ = np.asarray(artifact["scaler_scale"], dtype=float)
    centers = np.asarray(artifact["centers_standard"], dtype=float)
    band_by_label = {int(label): band for label, band in artifact["band_by_label"].items()}

    raw = vectors(production)
    scaled = (raw - mean) / scale_
    # 到各簇中心的标准化欧氏距离，取最近簇。
    distances_all = np.linalg.norm(scaled[:, None, :] - centers[None, :, :], axis=2)
    labels = distances_all.argmin(axis=1)
    grades = [
        {"serial": entry["serial"], "band": band_by_label[int(label)],
         "distance": round(float(distances_all[i, label]), 5),
         **{feature: float(entry[feature]) for feature in FEATURES}}
        for i, (entry, label) in enumerate(zip(production, labels, strict=True))
    ]
    return grades


def classify(reference, production):
    """保留旧签名：即时拟合并推断（供测试与无持久化场景使用）。"""
    artifact = fit_model(reference)
    grades = classify_with_artifact(artifact, production)
    diagnostics = {
        "reference_count": artifact["reference_count"],
        "inertia": artifact["inertia"],
        "centroids": artifact["centroids"],
    }
    return grades, diagnostics
