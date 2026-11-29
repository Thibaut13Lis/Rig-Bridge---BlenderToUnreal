// Copyright Epic Games, Inc. All Rights Reserved.

#include "UrbFactory.h"

#include "UrbPackageAsset.h"

#include "AssetRegistry/AssetRegistryModule.h"
#include "IPythonScriptPlugin.h"
#include "Misc/FeedbackContext.h"
#include "Misc/Paths.h"
#include "Serialization/JsonReader.h"
#include "Serialization/JsonSerializer.h"
#include "UObject/Package.h"

#define LOCTEXT_NAMESPACE "UniversalRigBridgeImporter"

UUrbImportFactory::UUrbImportFactory()
{
	bCreateNew = false;
	bText = false;
	bEditorImport = true;
	bEditAfterNew = false;
	SupportedClass = UUrbPackageAsset::StaticClass();
	ImportPriority = DefaultImportPriority;
	Formats.Add(TEXT("urb;Universal Rig Bridge package"));
}

bool UUrbImportFactory::FactoryCanImport(const FString& Filename)
{
	return FPaths::GetExtension(Filename).Equals(TEXT("urb"), ESearchCase::IgnoreCase);
}

UObject* UUrbImportFactory::FactoryCreateFile(
	UClass* InClass,
	UObject* InParent,
	FName InName,
	EObjectFlags Flags,
	const FString& Filename,
	const TCHAR* Parms,
	FFeedbackContext* Warn,
	bool& bOutOperationCanceled
)
{
	bOutOperationCanceled = false;

	IPythonScriptPlugin* Python = IPythonScriptPlugin::Get();
	if (Python == nullptr || !Python->IsPythonInitialized())
	{
		if (Warn != nullptr)
		{
			Warn->Logf(
				ELogVerbosity::Error,
				TEXT("Universal Rig Bridge: Python is not available, so the package cannot be imported.")
			);
		}
		return nullptr;
	}

	// The factory is asked for one asset, but a package produces several.  The
	// asset that represents the drop is created here; the meshes and animations
	// are created by the Python importer in the same folder.
	UUrbPackageAsset* Record = NewObject<UUrbPackageAsset>(InParent, UUrbPackageAsset::StaticClass(), InName, Flags);
	Record->SourcePath = FPaths::ConvertRelativePathToFull(Filename);

	// InParent is the package AssetTools created for the dropped file, e.g.
	// "/Game/Dropped/TwoRigs", so the generated assets land in their own folder
	// next to the record instead of being scattered across the destination.
	const FString Destination = InParent != nullptr ? InParent->GetName() : FString(TEXT("/Game"));
	Record->DestinationPath = Destination;
	Record->PackageName = FPaths::GetBaseFilename(Filename);

	// The paths are embedded as Python literals: script arguments are not
	// forwarded to ExecPythonCommandEx, and environment variables written here are
	// not visible to the already-running interpreter.  Forward slashes are valid
	// in Windows paths and avoid escaping backslashes in the literal.
	auto ToLiteral = [](const FString& InPath)
	{
		FString Forward = InPath;
		Forward.ReplaceInline(TEXT("\\"), TEXT("/"));
		Forward.ReplaceInline(TEXT("'"), TEXT("\\'"));
		return Forward;
	};

	const FString Script = FString::Printf(
		TEXT(
			"import unreal\n"
			"package = '%s'\n"
			"destination = '%s'\n"
			"import urb_importer\n"
			"result = urb_importer.import_package(package, destination, True)\n"
			// Reported back as a JSON document so the factory can store the asset
			// paths on the record asset without a second round-trip to Python.
			"import json\n"
			"unreal.log('[URB_RESULT]' + json.dumps(result))\n"
		),
		*ToLiteral(Record->SourcePath),
		*ToLiteral(Destination)
	);

	FPythonCommandEx Command;
	Command.Command = Script;
	Command.ExecutionMode = EPythonCommandExecutionMode::ExecuteFile;
	Command.FileExecutionScope = EPythonFileExecutionScope::Private;

	const bool bRan = Python->ExecPythonCommandEx(Command);

	// Read the summary the importer printed.  A missing marker simply leaves the
	// record with its basic fields; it is metadata, not the import result.
	for (const FPythonLogOutputEntry& Entry : Command.LogOutput)
	{
		if (Entry.Type != EPythonLogOutputType::Info)
		{
			continue;
		}
		int32 Marker = INDEX_NONE;
		if (!Entry.Output.FindChar(TEXT('['), Marker))
		{
			continue;
		}
		const FString Prefix = TEXT("[URB_RESULT]");
		if (!Entry.Output.Mid(Marker).StartsWith(Prefix))
		{
			continue;
		}
		const FString Json = Entry.Output.Mid(Marker + Prefix.Len());

		TSharedPtr<FJsonObject> Summary;
		const TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(Json);
		if (!FJsonSerializer::Deserialize(Reader, Summary) || !Summary.IsValid())
		{
			break;
		}

		Record->Skeletons.Reset();
		const TArray<TSharedPtr<FJsonValue>>* SkeletonValues = nullptr;
		if (Summary->TryGetArrayField(TEXT("skeletons"), SkeletonValues))
		{
			for (const TSharedPtr<FJsonValue>& Value : *SkeletonValues)
			{
				Record->Skeletons.Add(Value->AsString());
			}
		}

		Record->ImportedAssets.Reset();
		const TArray<TSharedPtr<FJsonValue>>* MeshValues = nullptr;
		if (Summary->TryGetArrayField(TEXT("meshes"), MeshValues))
		{
			for (const TSharedPtr<FJsonValue>& Value : *MeshValues)
			{
				Record->ImportedAssets.AddUnique(FSoftObjectPath(Value->AsString()));
			}
		}
		const TArray<TSharedPtr<FJsonValue>>* AnimationValues = nullptr;
		if (Summary->TryGetArrayField(TEXT("animations"), AnimationValues))
		{
			for (const TSharedPtr<FJsonValue>& Value : *AnimationValues)
			{
				Record->ImportedAssets.AddUnique(
					FSoftObjectPath(Destination / Value->AsString())
				);
			}
		}
		const TArray<TSharedPtr<FJsonValue>>* ControlRigValues = nullptr;
		if (Summary->TryGetArrayField(TEXT("control_rigs"), ControlRigValues))
		{
			for (const TSharedPtr<FJsonValue>& Value : *ControlRigValues)
			{
				Record->ImportedAssets.AddUnique(
					FSoftObjectPath(Destination / Value->AsString())
				);
			}
		}
		break;
	}

	if (!bRan)
	{
		Record->ImportSucceeded = false;
		if (Warn != nullptr)
		{
			Warn->Logf(
				ELogVerbosity::Error,
				TEXT("Universal Rig Bridge: import failed.\n%ls"),
				*Command.CommandResult
			);
		}
		// Keep the record so the failure is visible in the Content Browser.
		return Record;
	}

	Record->ImportSucceeded = true;
	// The importer may have adjusted the folder (it creates a sub-folder per rig
	// set); mirror what it actually used.
	Record->DestinationPath = Destination;

	FAssetRegistryModule::AssetCreated(Record);
	Record->MarkPackageDirty();

	return Record;
}

#undef LOCTEXT_NAMESPACE
