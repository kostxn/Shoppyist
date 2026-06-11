# =========================
# PCA + K-MEANS CLUSTERING
# COMPANY POLITICAL ALIGNMENT
# =========================

library(dplyr)
library(ggplot2)
library(factoextra)
library(readr)

# -------------------------
# LOAD DATA
# -------------------------

df <- read_csv("2024_company_final_scores.csv")

# -------------------------
# SELECT VARIABLES
# -------------------------

political_data <- df %>%
  select(
    abortion_score,
    gun_score,
    union_score,
    env_score
  ) %>%
  mutate(across(everything(), as.numeric)) %>%
  na.omit()

# -------------------------
# SCALE DATA
# -------------------------

scaled_data <- scale(political_data)

# -------------------------
# K-MEANS
# -------------------------

set.seed(123)

kmeans_result <- kmeans(
  scaled_data,
  centers = 3,
  nstart = 25
)

# -------------------------
# PCA
# -------------------------

pca <- prcomp(scaled_data)

# Flip PC1 orientation
pca$x[,1] <- -pca$x[,1]
pca$rotation[,1] <- -pca$rotation[,1]

# -------------------------
# CLEAN VARIABLE LABELS
# -------------------------

rownames(pca$rotation) <- c(
  "Abortion",
  "Gun Policy",
  "Labor / Unions",
  "Environment"
)

# -------------------------
# CLUSTER LABELS
# -------------------------

cluster_means <- data.frame(
  cluster = kmeans_result$cluster,
  ideology = rowMeans(political_data)
)

cluster_order <- cluster_means %>%
  group_by(cluster) %>%
  summarise(avg_score = mean(ideology)) %>%
  arrange(avg_score)

cluster_names <- c(
  "Conservative",
  "Moderate",
  "Progressive"
)

cluster_map <- setNames(
  cluster_names,
  cluster_order$cluster
)

plot_clusters <- factor(
  cluster_map[as.character(kmeans_result$cluster)],
  levels = cluster_names
)

# -------------------------
# PLOT
# -------------------------

fviz_pca_biplot(
  pca,
  geom.ind = "point",
  col.ind = plot_clusters,
  palette = c(
    "Conservative" = "#d73027",
    "Moderate" = "#66bd63",
    "Progressive" = "#4575b4"
  ),
  addEllipses = TRUE,
  ellipse.alpha = 0.18,
  label = "var",
  col.var = "black",
  repel = TRUE,
  pointsize = 1.3
) +
  labs(
    title = "Company Political Alignment",
    subtitle = "PCA + K-Means Clustering",
    x = "Principal Component 1",
    y = "Principal Component 2",
    color = "Political Cluster"
  ) +
  theme_minimal(base_size = 30) +
  theme(
    plot.title = element_text(
      size = 30,
      face = "bold"
    ),
    plot.subtitle = element_text(
      size = 48
    ),
    legend.position = "right"
  )

# -------------------------
# CLUSTER SUMMARY
# -------------------------

cluster_output <- political_data %>%
  mutate(cluster = plot_clusters)

cluster_output %>%
  group_by(cluster) %>%
  summarise(across(everything(), mean))