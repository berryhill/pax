package uk.co.mrsheep.halive.ui.profiles

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.view.Gravity
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.fragment.app.FragmentManager
import com.google.android.material.button.MaterialButton
import com.google.android.material.card.MaterialCardView
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.launch
import uk.co.mrsheep.halive.HAGeminiApp
import uk.co.mrsheep.halive.core.ProfileExportImport
import uk.co.mrsheep.halive.core.ProfileSource
import uk.co.mrsheep.halive.ui.skills.SkillsInspectorBottomSheet

/**
 * Modular Pax v3 Profiles tab renderer (#17):
 * - Personality list with active selection, inline Edit sheet, + New, JSON Export/Import,
 *   shared HA sync, and direct Skills Inspector entry point.
 */
class ProfilesTabRenderer(
    private val context: Context,
    private val scope: CoroutineScope,
    private val fragmentManager: FragmentManager,
    private val onSwitchProfile: (String) -> Unit
) {

    fun render(container: LinearLayout) {
        container.removeAllViews()
        val app = context.applicationContext as HAGeminiApp

        // Header + actions
        val header = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(4, 4, 4, 10)
        }
        header.addView(TextView(context).apply {
            text = "Profiles & Skills"
            textSize = 18f
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        })
        header.addView(MaterialButton(context).apply {
            text = "+ New"
            isAllCaps = false
            textSize = 12f
            setOnClickListener {
                ProfileEditorBottomSheet.newInstance(null).apply {
                    onSaved = { render(container) }
                }.show(fragmentManager, "ProfileEditorBottomSheet")
            }
        })
        container.addView(header)

        // Quick toolbar: Skills Inspector, Export JSON, Import JSON, Sync HA
        val toolbar = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            setPadding(0, 0, 0, 12)
        }
        toolbar.addView(smallBtn("Skills Inspector") {
            SkillsInspectorBottomSheet.newInstance().show(fragmentManager, "SkillsInspectorBottomSheet")
        })
        toolbar.addView(smallBtn("Export JSON") {
            val exported = ProfileExportImport.exportProfiles(app.profileService.getAllProfiles())
            val clipboard = context.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
            clipboard.setPrimaryClip(ClipData.newPlainText("Pax Profiles JSON", exported))
            Toast.makeText(context, "Profiles JSON copied to clipboard", Toast.LENGTH_SHORT).show()
        })
        toolbar.addView(smallBtn("Import JSON") {
            showImportDialog(container)
        })
        if (app.profileService.isRemoteAvailable()) {
            toolbar.addView(smallBtn("Sync HA") {
                scope.launch {
                    app.profileService.refreshProfiles()
                    render(container)
                    Toast.makeText(context, "Synced shared HA profiles", Toast.LENGTH_SHORT).show()
                }
            })
        }
        container.addView(toolbar)

        scope.launch {
            val profiles = app.profileService.getAllProfiles()
            val activeId = app.profileService.getActiveProfile()?.id

            for (profile in profiles) {
                val isActive = profile.id == activeId
                val card = MaterialCardView(context).apply {
                    radius = 12f * context.resources.displayMetrics.density
                    cardElevation = 0f
                    setContentPadding(24, 18, 24, 18)
                    layoutParams = LinearLayout.LayoutParams(
                        LinearLayout.LayoutParams.MATCH_PARENT,
                        LinearLayout.LayoutParams.WRAP_CONTENT
                    ).apply { bottomMargin = (10 * context.resources.displayMetrics.density).toInt() }
                }
                val col = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
                val sourceTag = if (profile.source == ProfileSource.SHARED) " · SHARED" else ""
                val activeTag = if (isActive) " (Active)" else ""
                col.addView(TextView(context).apply {
                    text = "${profile.name}$activeTag$sourceTag"
                    textSize = 15f
                })
                val skillsLabel = if (profile.pinnedSkills.isEmpty()) {
                    "Mode: ${profile.skillActivationMode.name.lowercase()}"
                } else {
                    "Pinned: ${profile.pinnedSkills.joinToString(", ")}"
                }
                col.addView(TextView(context).apply {
                    text = "${profile.voice} · ${profile.model} · thinking=${profile.thinkingLevel}\n$skillsLabel"
                    textSize = 12f
                    setPadding(0, 4, 0, 8)
                })

                val row = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL }
                if (!isActive) {
                    row.addView(smallBtn("Activate") {
                        onSwitchProfile(profile.id)
                        render(container)
                    })
                }
                row.addView(smallBtn("Edit") {
                    ProfileEditorBottomSheet.newInstance(profile.id).apply {
                        onSaved = { render(container) }
                    }.show(fragmentManager, "ProfileEditorBottomSheet")
                })
                row.addView(smallBtn("Duplicate") {
                    scope.launch {
                        app.profileService.duplicateProfile(profile.id, "${profile.name} Copy")
                        render(container)
                    }
                })
                if (profiles.size > 1 && !isActive) {
                    row.addView(smallBtn("Delete") {
                        AlertDialog.Builder(context)
                            .setTitle("Delete Profile?")
                            .setMessage("Permanently delete '${profile.name}'?")
                            .setNegativeButton("Cancel", null)
                            .setPositiveButton("Delete") { _, _ ->
                                scope.launch {
                                    app.profileService.deleteProfile(profile.id)
                                    render(container)
                                }
                            }
                            .show()
                    })
                }
                col.addView(row)
                card.addView(col)
                container.addView(card)
            }
        }
    }

    private fun showImportDialog(container: LinearLayout) {
        val app = context.applicationContext as HAGeminiApp
        val input = EditText(context).apply {
            hint = "Paste exported Pax Profiles JSON..."
            minLines = 5
        }
        AlertDialog.Builder(context)
            .setTitle("Import Profiles JSON")
            .setView(input)
            .setNegativeButton("Cancel", null)
            .setPositiveButton("Import") { _, _ ->
                val raw = input.text?.toString().orEmpty()
                val res = ProfileExportImport.importProfiles(raw, app.profileService.getAllProfiles())
                res.onSuccess { imported ->
                    scope.launch {
                        for (p in imported.profiles) {
                            app.profileService.createProfile(p)
                        }
                        render(container)
                        Toast.makeText(context, "Imported ${imported.profiles.size} profile(s)", Toast.LENGTH_SHORT).show()
                    }
                }.onFailure { err ->
                    Toast.makeText(context, "Import failed: ${err.message}", Toast.LENGTH_SHORT).show()
                }
            }
            .show()
    }

    private fun smallBtn(label: String, onClick: () -> Unit): MaterialButton =
        MaterialButton(context, null, com.google.android.material.R.attr.materialButtonOutlinedStyle).apply {
            text = label
            isAllCaps = false
            textSize = 11f
            minWidth = 0
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            ).apply { marginEnd = (6 * context.resources.displayMetrics.density).toInt() }
            setOnClickListener { onClick() }
        }
}
