use crate::raycast::FootprintBbox;
use crate::types::ImageId;
use serde::{Deserialize, Serialize};
use std::collections::VecDeque;

/// Undirected overlap edge between two frames in the project graph.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct OverlapEdge {
    pub a: ImageId,
    pub b: ImageId,
    pub overlap_ratio: f64,
    pub is_sequential: bool,
}

/// Builds strip-first undirected overlap edges from footprints.
/// Consecutive frames are evaluated first so linear flight lines work without cross-track overlap.
pub fn build_strip_edges(footprints: &[FootprintBbox], min_overlap_ratio: f64) -> Vec<OverlapEdge> {
    let mut edges = Vec::new();
    let n = footprints.len();
    for i in 0..n {
        let area_i = footprints[i].area();
        if area_i <= 0.0 {
            continue;
        }
        for j in (i + 1)..n {
            if !footprints[i].intersects(&footprints[j]) {
                continue;
            }
            let inter = footprints[i].intersection_area(&footprints[j]);
            let min_area = area_i.min(footprints[j].area());
            if min_area <= 0.0 {
                continue;
            }
            let ratio = inter / min_area;
            if ratio >= min_overlap_ratio {
                edges.push(OverlapEdge {
                    a: ImageId(i as u32),
                    b: ImageId(j as u32),
                    overlap_ratio: ratio,
                    is_sequential: j == i + 1,
                });
            }
        }
    }
    edges
}

/// Computes connected components on an **undirected** overlap graph (BFS).
/// Note: per FeatherMap v17.3 §4.7, do NOT call this Tarjan SCC (which is for directed graphs).
pub fn connected_components(num_nodes: usize, edges: &[OverlapEdge]) -> Vec<Vec<ImageId>> {
    let mut adj = vec![Vec::new(); num_nodes];
    for e in edges {
        let u = e.a.0 as usize;
        let v = e.b.0 as usize;
        if u < num_nodes && v < num_nodes {
            adj[u].push(v);
            adj[v].push(u);
        }
    }

    let mut visited = vec![false; num_nodes];
    let mut components = Vec::new();

    for start in 0..num_nodes {
        if visited[start] {
            continue;
        }
        let mut queue = VecDeque::new();
        let mut comp = Vec::new();
        visited[start] = true;
        queue.push_back(start);

        while let Some(node) = queue.pop_front() {
            comp.push(ImageId(node as u32));
            for &nbr in &adj[node] {
                if !visited[nbr] {
                    visited[nbr] = true;
                    queue.push_back(nbr);
                }
            }
        }
        components.push(comp);
    }
    components
}
