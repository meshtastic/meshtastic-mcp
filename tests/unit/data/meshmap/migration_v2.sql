-- SPDX-FileCopyrightText: Meshtastic contributors
-- SPDX-License-Identifier: GPL-3.0-only
-- Copy of meshtasticd's MeshMap migration to schema v2 (src/modules/Native/MeshMapModule.cpp, MIGRATIONS[1]).
ALTER TABLE rx_frame ADD COLUMN fei_hz REAL;
ALTER TABLE rx_corrupt ADD COLUMN fei_hz REAL;
