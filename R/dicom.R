#' List all DICOM series in a study directory
#'
#' Recurses into subdirectories, groups files by \code{SeriesInstanceUID},
#' and returns summary metadata for each series so the caller can pick
#' which one to load.
#'
#' @param study_dir Study-level directory (may contain subdirectories per
#'   series).
#'
#' @return A data frame with one row per series and columns
#'   \code{series_uid}, \code{series_number}, \code{series_description},
#'   \code{modality}, \code{num_files}, \code{num_frames},
#'   \code{num_slices}, \code{num_phases}, \code{rows}, \code{columns},
#'   plus a \code{files} list-column of file paths.  Sorted by
#'   \code{series_number}.
#'
#' @export
list_dicom_series <- function(study_dir) {
  .check_dicom_deps()
  study_dir <- normalizePath(study_dir, mustWork = TRUE)

  all_files <- list.files(study_dir, recursive = TRUE, full.names = TRUE)
  all_files <- all_files[!grepl("^\\.", basename(all_files))]
  all_files <- all_files[basename(all_files) != "DICOMDIR"]
  all_files <- all_files[!dir.exists(all_files)]

  series <- list()
  for (f in sort(all_files)) {
    dcm <- tryCatch(
      oro.dicom::readDICOMFile(f, pixelData = FALSE),
      error = function(e) NULL
    )
    if (is.null(dcm)) next
    hdr <- dcm$hdr
    uid <- .oro_hdr_value(hdr, "SeriesInstanceUID")
    if (is.null(uid)) next

    n_frames <- as.integer(.oro_hdr_value(hdr, "NumberOfFrames", "1"))

    # Collect slice-position keys (multi-frame files repeat
    # ImagePositionPatient once per frame in the flattened header)
    ipp_vals <- hdr$value[hdr$name == "ImagePositionPatient"]
    pos_keys <- vapply(ipp_vals, function(v) {
      nums <- .parse_dcm_nums(v)
      if (is.null(nums)) return(NA_character_)
      paste(round(nums, 2), collapse = ",")
    }, character(1), USE.NAMES = FALSE)
    pos_keys <- pos_keys[!is.na(pos_keys)]

    if (is.null(series[[uid]])) {
      series[[uid]] <- list(
        series_uid = uid,
        series_number = as.integer(.oro_hdr_value(hdr, "SeriesNumber", NA)),
        series_description = .oro_hdr_value(hdr, "SeriesDescription", ""),
        modality = .oro_hdr_value(hdr, "Modality", ""),
        rows = as.integer(.oro_hdr_value(hdr, "Rows", NA)),
        columns = as.integer(.oro_hdr_value(hdr, "Columns", NA)),
        num_files = 0L,
        num_frames = 0L,
        positions = character(0),
        files = character(0)
      )
    }
    s <- series[[uid]]
    s$num_files <- s$num_files + 1L
    s$num_frames <- s$num_frames + n_frames
    s$positions <- unique(c(s$positions, pos_keys))
    s$files <- c(s$files, f)
    series[[uid]] <- s
  }

  if (length(series) == 0L) {
    return(data.frame(
      series_uid = character(0), series_number = integer(0),
      series_description = character(0), modality = character(0),
      num_files = integer(0), num_frames = integer(0),
      num_slices = integer(0), num_phases = integer(0),
      rows = integer(0), columns = integer(0)
    ))
  }

  out <- do.call(rbind, lapply(series, function(s) {
    n_slices <- max(length(s$positions), 1L)
    data.frame(
      series_uid = s$series_uid,
      series_number = s$series_number,
      series_description = s$series_description,
      modality = s$modality,
      num_files = s$num_files,
      num_frames = s$num_frames,
      num_slices = n_slices,
      num_phases = max(s$num_frames %/% n_slices, 1L),
      rows = s$rows,
      columns = s$columns,
      stringsAsFactors = FALSE
    )
  }))
  out$files <- lapply(series, function(s) s$files)
  out <- out[order(ifelse(is.na(out$series_number), 0L, out$series_number)), ]
  rownames(out) <- NULL
  out
}


#' Auto-detect the short-axis cine series in a study directory
#'
#' Scans all series and picks the one most likely to be a SA cine stack
#' based on heuristics: multiple slices, multiple phases, and keywords in
#' the series description.
#'
#' @param study_dir Study-level directory.
#' @param description_pattern Optional regex matched against
#'   \code{SeriesDescription}.  Defaults to a built-in pattern for common
#'   SA cine naming conventions.
#'
#' @return Path to the directory containing the selected series' files.
#'
#' @export
find_cine_series <- function(study_dir, description_pattern = NULL) {
  all_series <- list_dicom_series(study_dir)
  if (nrow(all_series) == 0L) {
    stop("No DICOM series found in ", study_dir, call. = FALSE)
  }

  if (is.null(description_pattern)) {
    description_pattern <- "(?i)(sa\\b|short.?ax|cine|ssfp|trufi|btfe)"
  }

  scores <- vapply(seq_len(nrow(all_series)), function(i) {
    s <- all_series[i, ]
    score <- 0
    if (grepl(description_pattern, s$series_description, perl = TRUE)) {
      score <- score + 10
    }
    if (s$num_slices >= 3) score <- score + 5
    if (s$num_phases >= 5) score <- score + 5
    score + min(s$num_files / 100, 3)
  }, numeric(1))

  best_i <- which.max(scores)
  if (scores[best_i] < 5) {
    descriptions <- paste(sprintf(
      "  [%s] %s (%d slices x %d phases, %d files)",
      all_series$series_number, all_series$series_description,
      all_series$num_slices, all_series$num_phases, all_series$num_files
    ), collapse = "\n")
    stop("Could not auto-detect a cine series in ", study_dir,
         ". Available series:\n", descriptions,
         "\n\nPass the series directory explicitly, or use ",
         "description_pattern= to match your naming convention.",
         call. = FALSE)
  }

  dirs <- unique(dirname(all_series$files[[best_i]]))
  if (length(dirs) == 1L) dirs else study_dir
}


#' Read a DICOM directory into structured metadata plus base64 images
#'
#' Uses \pkg{oro.dicom} to read a DICOM series directory.  Handles both
#' static stacks (one phase) and cine MRI (multiple phases per slice
#' location), including enhanced multi-frame files.  Frames are grouped
#' by slice position and sorted along the stack normal axis; phases are
#' ordered by trigger time.
#'
#' @param dicom_dir Directory containing DICOM files for one series.
#' @param window_center,window_width Optional windowing overrides.  If
#'   \code{NULL}, values from the DICOM header are used, falling back to
#'   the pixel range of the first frame.
#'
#' @return A list with elements \code{slices} (per-slice spatial metadata
#'   and an \code{images} list of base64 PNG data URIs),
#'   \code{num_phases}, and \code{num_slices}.
#'
#' @export
read_dicom_stack <- function(dicom_dir, window_center = NULL,
                             window_width = NULL) {
  .check_dicom_deps()
  dicom_dir <- normalizePath(dicom_dir, mustWork = TRUE)

  dcm_files <- list.files(dicom_dir, pattern = "\\.dcm$", full.names = TRUE)
  if (length(dcm_files) == 0L) {
    dcm_files <- list.files(dicom_dir, full.names = TRUE)
    dcm_files <- dcm_files[!grepl("^\\.", basename(dcm_files))]
    dcm_files <- dcm_files[basename(dcm_files) != "DICOMDIR"]
    dcm_files <- dcm_files[!dir.exists(dcm_files)]
  }
  if (length(dcm_files) == 0L) {
    stop("No DICOM files found in ", dicom_dir, call. = FALSE)
  }

  frames <- .expand_oro_dicom_frames(sort(dcm_files))
  if (length(frames) == 0L) {
    stop("No image frames could be extracted from ", dicom_dir,
         call. = FALSE)
  }

  # Stack normal from the first frame's orientation
  f0 <- frames[[1]]
  stack_normal <- .cross3(f0$row_direction, f0$col_direction)
  sn_len <- sqrt(sum(stack_normal^2))
  if (sn_len > 1e-12) stack_normal <- stack_normal / sn_len

  # Windowing: explicit override > header > pixel range of first frame
  wc <- window_center %||% f0$window_center
  ww <- window_width %||% f0$window_width
  if (is.null(wc) || is.null(ww) || is.na(wc) || is.na(ww)) {
    pix <- f0$pixel_data * f0$rescale_slope + f0$rescale_intercept
    wc <- (max(pix) + min(pix)) / 2
    ww <- max(pix) - min(pix)
    if (ww == 0) ww <- 1
  }

  # Group frames by slice position (projection onto the stack normal)
  slice_key <- vapply(frames, function(f) {
    round(sum(f$position * stack_normal), 2)
  }, numeric(1))
  unique_positions <- sort(unique(slice_key))

  slice_list <- lapply(unique_positions, function(pos) {
    group <- frames[slice_key == pos]
    group <- group[order(vapply(group, function(g) g$trigger_time %||% 0,
                                numeric(1)))]
    ref <- group[[1]]

    normal <- .cross3(ref$row_direction, ref$col_direction)
    nl <- sqrt(sum(normal^2))
    if (nl > 1e-12) normal <- normal / nl
    plane_d <- -sum(normal * ref$position)

    images <- lapply(group, function(g) {
      pix <- g$pixel_data * g$rescale_slope + g$rescale_intercept
      .frame_to_base64_png(pix, wc, ww)
    })

    list(
      position = as.list(ref$position),
      row_direction = as.list(ref$row_direction),
      col_direction = as.list(ref$col_direction),
      pixel_spacing = as.list(ref$pixel_spacing),
      rows = ref$rows,
      columns = ref$columns,
      plane_normal = as.list(normal),
      plane_d = plane_d,
      images = images
    )
  })

  num_phases <- max(vapply(slice_list, function(s) length(s$images),
                           integer(1)))

  # Pad slices that have fewer phases than the max
  slice_list <- lapply(slice_list, function(s) {
    while (length(s$images) < num_phases) {
      s$images <- c(s$images, s$images[length(s$images)])
    }
    s
  })

  list(
    slices = slice_list,
    num_phases = num_phases,
    num_slices = length(slice_list)
  )
}


#' Read a DICOM image stack for 3D overlay
#'
#' Uses \pkg{oro.dicom} to read a DICOM directory and produces an
#' \code{image_stack3d} scene primitive that can be rendered as textured
#' planes in a BabylonJS scene, with optional mesh clipping and contour
#' overlays.
#'
#' @param dicom_dir Path to a directory of DICOM files (a single series
#'   folder), \emph{or} a study-level directory containing subdirectories
#'   per series.  When a study directory is given the short-axis cine
#'   series is auto-detected (see \code{series} and
#'   \code{\link{find_cine_series}}).
#' @param series Optional regex pattern to match against
#'   \code{SeriesDescription} when \code{dicom_dir} is a study-level
#'   folder.  Ignored when \code{dicom_dir} already contains flat DICOM
#'   files.  Defaults to a built-in pattern for SA cine naming.
#' @param window_center Optional window center override. If \code{NULL}, the
#'   value from the DICOM header is used.
#' @param window_width Optional window width override.
#' @param name Optional primitive name for the scene graph.
#' @param opacity Image plane opacity (0--1).
#' @param clip_meshes If \code{TRUE}, the slice slider drives a scene clip
#'   plane on other meshes.
#' @param contours Optional pre-computed contour list.  A named list where
#'   each element is a 2-D list \code{[[phase]][[slice]]} of 3-column point
#'   matrices (or \code{NULL}).  See \code{\link{compute_contours3d}}.
#' @param contour_colors Optional named list of hex colour strings for each
#'   contour name.
#'
#' @return A list with class \code{c("babylon_image_stack", "list")} and
#'   \code{type = "image_stack3d"}.
#'
#' @examples
#' \dontrun{
#' stack <- image_stack3d("path/to/study")
#' contours <- compute_contours3d(list(lv_mesh), stack$slices, name = "endo")
#' stack$contours <- contours
#' plot3d(stack)
#' }
#'
#' @export
image_stack3d <- function(
  dicom_dir,
  series = NULL,
  window_center = NULL,
  window_width = NULL,
  name = NULL,
  opacity = 1,
  clip_meshes = TRUE,
  contours = NULL,
  contour_colors = NULL
) {
  .check_dicom_deps()
  dicom_dir <- normalizePath(dicom_dir, mustWork = TRUE)

  # Study-level directory (no flat files)? Auto-detect the cine series.
  flat_files <- list.files(dicom_dir, full.names = TRUE)
  flat_files <- flat_files[!grepl("^\\.", basename(flat_files))]
  flat_files <- flat_files[basename(flat_files) != "DICOMDIR"]
  flat_files <- flat_files[!dir.exists(flat_files)]
  if (length(flat_files) == 0L) {
    dicom_dir <- find_cine_series(dicom_dir, description_pattern = series)
    message("Auto-detected DICOM series in: ", dicom_dir)
  }

  stack <- read_dicom_stack(
    dicom_dir,
    window_center = window_center,
    window_width = window_width
  )

  prim <- c(
    list(type = "image_stack3d"),
    stack,
    list(opacity = opacity, clip_meshes = clip_meshes)
  )
  if (!is.null(name)) prim$name <- name
  if (!is.null(contours)) prim$contours <- contours
  if (!is.null(contour_colors)) prim$contour_colors <- contour_colors

  structure(prim, class = c("babylon_image_stack", "list"))
}


#' Compute mesh--plane intersection contours for each phase x slice
#'
#' Intersects each phase's mesh with every slice plane and chains the
#' resulting segments into ordered polylines suitable for drawing over
#' the slice images.
#'
#' @param meshes A list of meshes, one per phase.  Each mesh is either an
#'   \code{rgl::mesh3d} object (with \code{vb}/\code{it}) or a plain list
#'   with \code{vertices} (flat xyz vector or n x 3 matrix) and
#'   \code{indices} (0-based flat triangle indices).
#' @param slices The \code{slices} element from
#'   \code{\link{read_dicom_stack}} / \code{\link{image_stack3d}} output.
#' @param name Name key for the returned contour.
#'
#' @return A named list with one element (named \code{name}), which is a list
#'   of lists: \code{[[phase]][[slice]]} = list of xyz points or NULL.
#'
#' @export
compute_contours3d <- function(meshes, slices, name = "contour") {
  contour_array <- lapply(meshes, function(mesh) {
    mesh <- .as_contour_mesh(mesh)
    lapply(slices, function(sl) {
      normal <- unlist(sl$plane_normal)
      origin <- unlist(sl$position)
      tryCatch(
        .mesh_plane_intersection(mesh, normal, origin),
        error = function(e) NULL
      )
    })
  })

  stats::setNames(list(contour_array), name)
}


# --- Internal helpers --------------------------------------------------------

#' Error early if the DICOM reading/encoding packages are missing
#' @noRd
.check_dicom_deps <- function() {
  for (pkg in c("oro.dicom", "png", "base64enc")) {
    if (!requireNamespace(pkg, quietly = TRUE)) {
      stop("Package '", pkg, "' is required for DICOM support. ",
           "Install it with: install.packages('", pkg, "')", call. = FALSE)
    }
  }
}

#' Cross product of two 3-vectors
#' @noRd
.cross3 <- function(a, b) {
  c(a[2]*b[3] - a[3]*b[2],
    a[3]*b[1] - a[1]*b[3],
    a[1]*b[2] - a[2]*b[1])
}

#' Null-coalescing operator
#' @noRd
`%||%` <- function(a, b) if (!is.null(a)) a else b

#' Extract a single header value from an oro.dicom header data frame
#' @noRd
.oro_hdr_value <- function(hdr, tag_name, default = NULL) {
  idx <- which(hdr$name == tag_name)
  if (length(idx) == 0L) return(default)
  hdr$value[idx[1]]
}

#' Parse a separator-delimited numeric DICOM value string.
#' Handles both backslash-separated (classic) and space-separated (enhanced).
#' @noRd
.parse_dcm_nums <- function(val, default = NULL) {
  if (is.null(val) || is.na(val) || val == "") return(default)
  val <- trimws(as.character(val))
  parts <- if (grepl("\\\\", val)) {
    strsplit(val, "\\\\")[[1]]
  } else {
    strsplit(val, "\\s+")[[1]]
  }
  parts <- parts[nzchar(parts)]
  if (length(parts) == 0L) return(default)
  as.numeric(parts)
}

#' Expand oro.dicom files into per-frame records (multi-frame aware)
#'
#' Reads each file with \code{oro.dicom::readDICOMFile}, detects multi-frame
#' via NumberOfFrames, and returns a flat list of per-frame records with
#' pixel data and spatial metadata.  Pixel matrices are (rows x columns)
#' with the first row at the top of the image (\code{flipud = FALSE}), so
#' pixel order agrees with the row/col direction metadata.
#' @noRd
.expand_oro_dicom_frames <- function(dcm_files) {
  frames <- list()

  for (fpath in dcm_files) {
    dcm <- tryCatch(
      oro.dicom::readDICOMFile(fpath, flipud = FALSE),
      error = function(e) NULL
    )
    if (is.null(dcm)) next

    hdr <- dcm$hdr
    img <- dcm$img  # (rows x cols) or (rows x cols x n_frames)

    n_frames <- as.integer(.oro_hdr_value(hdr, "NumberOfFrames", "1"))
    rows     <- as.integer(.oro_hdr_value(hdr, "Rows"))
    cols     <- as.integer(.oro_hdr_value(hdr, "Columns"))
    wc_hdr   <- as.numeric(.oro_hdr_value(hdr, "WindowCenter"))
    ww_hdr   <- as.numeric(.oro_hdr_value(hdr, "WindowWidth"))
    slope    <- as.numeric(.oro_hdr_value(hdr, "RescaleSlope", "1"))
    icept    <- as.numeric(.oro_hdr_value(hdr, "RescaleIntercept", "0"))
    if (is.na(slope)) slope <- 1
    if (is.na(icept)) icept <- 0

    iop <- .parse_dcm_nums(.oro_hdr_value(hdr, "ImageOrientationPatient"),
                           c(1, 0, 0, 0, 1, 0))
    ps  <- .parse_dcm_nums(.oro_hdr_value(hdr, "PixelSpacing"), c(1, 1))
    base_ipp <- .parse_dcm_nums(.oro_hdr_value(hdr, "ImagePositionPatient"),
                                c(0, 0, 0))

    if (n_frames > 1 && length(dim(img)) == 3) {
      # --- Enhanced multi-frame ---
      # Per-frame ImagePositionPatient: the tag repeats once per frame
      # inside PerFrameFunctionalGroupsSequence, and oro.dicom flattens
      # the nested tags into the header data frame in frame order.
      ipp_idx <- which(hdr$name == "ImagePositionPatient")
      per_frame_ipp <- list()
      if (length(ipp_idx) >= n_frames) {
        for (fi in seq_len(n_frames)) {
          per_frame_ipp[[fi]] <- .parse_dcm_nums(hdr$value[ipp_idx[fi]],
                                                 base_ipp)
        }
      }

      # Per-frame temporal index, same flattening rule
      tpi_idx <- which(hdr$name == "TemporalPositionIndex")
      if (length(tpi_idx) >= n_frames) {
        per_frame_tt <- as.numeric(hdr$value[tpi_idx[seq_len(n_frames)]])
      } else {
        per_frame_tt <- seq_len(n_frames)
      }

      for (fi in seq_len(n_frames)) {
        frame_ipp <- if (fi <= length(per_frame_ipp)) {
          per_frame_ipp[[fi]]
        } else {
          base_ipp
        }

        frames[[length(frames) + 1L]] <- list(
          pixel_data = img[, , fi],
          position = frame_ipp,
          row_direction = iop[1:3],
          col_direction = iop[4:6],
          pixel_spacing = ps,
          rows = rows,
          columns = cols,
          window_center = wc_hdr,
          window_width = ww_hdr,
          rescale_slope = slope,
          rescale_intercept = icept,
          trigger_time = per_frame_tt[fi]
        )
      }
    } else {
      # --- Classic single-frame ---
      pd <- if (length(dim(img)) == 2) img else img[, , 1]
      inst  <- as.numeric(.oro_hdr_value(hdr, "InstanceNumber", "0"))
      ttime <- as.numeric(.oro_hdr_value(hdr, "TriggerTime"))

      frames[[length(frames) + 1L]] <- list(
        pixel_data = pd,
        position = base_ipp,
        row_direction = iop[1:3],
        col_direction = iop[4:6],
        pixel_spacing = ps,
        rows = rows,
        columns = cols,
        window_center = wc_hdr,
        window_width = ww_hdr,
        rescale_slope = slope,
        rescale_intercept = icept,
        trigger_time = if (!is.na(ttime)) ttime else inst
      )
    }
  }

  frames
}

#' Apply DICOM windowing and encode a pixel matrix as base64 PNG
#' @noRd
.frame_to_base64_png <- function(img_data, wc, ww) {
  if (is.null(wc) || is.null(ww) || is.na(wc) || is.na(ww)) {
    wc <- (max(img_data) + min(img_data)) / 2
    ww <- max(img_data) - min(img_data)
    if (ww == 0) ww <- 1
  }

  low <- wc - ww / 2
  high <- wc + ww / 2
  img_norm <- (img_data - low) / (high - low)
  img_norm[img_norm < 0] <- 0
  img_norm[img_norm > 1] <- 1

  tmp <- tempfile(fileext = ".png")
  on.exit(unlink(tmp), add = TRUE)
  png::writePNG(img_norm, tmp)
  raw_bytes <- readBin(tmp, "raw", file.info(tmp)$size)
  b64 <- base64enc::base64encode(raw_bytes)
  paste0("data:image/png;base64,", b64)
}

#' Coerce supported mesh representations to a vb/it mesh3d-style list
#' @noRd
.as_contour_mesh <- function(mesh) {
  if (!is.null(mesh$vb) && !is.null(mesh$it)) return(mesh)
  if (!is.null(mesh$vertices) && !is.null(mesh$indices)) {
    verts <- mesh$vertices
    if (!is.matrix(verts)) verts <- matrix(verts, ncol = 3, byrow = TRUE)
    faces <- matrix(as.integer(mesh$indices) + 1L, nrow = 3)
    return(list(vb = rbind(t(verts), 1), it = faces))
  }
  stop("Unsupported mesh type for contour computation: expected mesh3d ",
       "(vb/it) or a list with vertices/indices.", call. = FALSE)
}

#' Compute mesh-plane intersection as an ordered polyline
#'
#' Collects one segment per plane-crossing triangle, then chains the
#' segments into an ordered polyline with \code{.chain_segments}.
#' @noRd
.mesh_plane_intersection <- function(mesh, plane_normal, plane_origin) {
  verts <- t(mesh$vb[1:3, , drop = FALSE])  # n x 3
  d <- as.numeric((verts - matrix(plane_origin, nrow = nrow(verts),
                                  ncol = 3, byrow = TRUE)) %*% plane_normal)

  faces <- t(mesh$it)  # n_faces x 3
  segments <- list()
  for (fi in seq_len(nrow(faces))) {
    tri <- faces[fi, ]
    crossings <- list()
    for (ei in list(c(1, 2), c(2, 3), c(3, 1))) {
      d1 <- d[tri[ei[1]]]
      d2 <- d[tri[ei[2]]]
      if (d1 * d2 < 0) {
        t_val <- d1 / (d1 - d2)
        crossings[[length(crossings) + 1L]] <-
          verts[tri[ei[1]], ] + t_val * (verts[tri[ei[2]], ] - verts[tri[ei[1]], ])
      }
    }
    if (length(crossings) == 2L) {
      segments[[length(segments) + 1L]] <- crossings
    }
  }

  if (length(segments) == 0L) return(NULL)

  pts_mat <- .chain_segments(segments)
  lapply(seq_len(nrow(pts_mat)), function(i) as.list(pts_mat[i, ]))
}

#' Chain line segments into an ordered polyline (greedy nearest-neighbour)
#'
#' Port of the Python \code{_chain_segments}: starts from the first
#' segment and repeatedly appends the remaining segment whose nearer
#' endpoint is closest to the current chain tail.
#'
#' @param segments List of 2-element lists of xyz points.
#' @param tol Distance tolerance for connecting segment endpoints.
#' @return Matrix of ordered polyline points (n x 3).
#' @noRd
.chain_segments <- function(segments, tol = 1e-6) {
  remaining <- seq_along(segments)[-1]
  chain <- list(segments[[1]][[1]], segments[[1]][[2]])

  while (length(remaining) > 0L) {
    tail_pt <- chain[[length(chain)]]
    best_idx <- NA_integer_
    best_dist <- Inf
    flip <- FALSE
    for (idx in remaining) {
      d0 <- sqrt(sum((segments[[idx]][[1]] - tail_pt)^2))
      d1 <- sqrt(sum((segments[[idx]][[2]] - tail_pt)^2))
      if (d0 < best_dist) {
        best_dist <- d0
        best_idx <- idx
        flip <- FALSE
      }
      if (d1 < best_dist) {
        best_dist <- d1
        best_idx <- idx
        flip <- TRUE
      }
    }
    if (best_dist > tol * 100) break  # no more connectable segments
    remaining <- remaining[remaining != best_idx]
    chain[[length(chain) + 1L]] <-
      if (flip) segments[[best_idx]][[1]] else segments[[best_idx]][[2]]
  }

  do.call(rbind, chain)
}
